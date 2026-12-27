package netlog

import (
	"net/netip"
	"os"
	"path/filepath"
	"slices"
	"testing"
	"time"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

func TestRequest(t *testing.T) {
	full := "GET /secret?token=1 HTTP/1.1\r\nHost: App.example.com:8080\r\nCookie: a=b\r\nCF-Connecting-IP: 2001:db8::9\r\n\r\nHost: body.example\r\n"
	req, ok := parseRequest([]byte(full))
	if !ok || req.host != "app.example.com" || req.visitor.String() != "2001:db8::9" {
		t.Errorf("got %+v %v", req, ok)
	}
	for n := range full { // cut off anywhere, it must not crash or return part of a value
		req, _ := parseRequest([]byte(full[:n]))
		if (req.host != "" && req.host != "app.example.com") || (req.visitor.IsValid() && req.visitor.String() != "2001:db8::9") {
			t.Fatalf("cut off after %d bytes: got %+v", n, req)
		}
	}
	for data, want := range map[string]bool{
		"POST / HTTP/1.1\r\nHost: <script>\r\nCf-Connecting-Ip: x\r\n\r\n": true,
		"GET started with\r\nbut is an upload":                             false,
		"HTTP/1.1 200 OK\r\n\r\n":                                          false,
	} {
		if req, ok := parseRequest([]byte(data)); ok != want || req.host != "" || req.visitor.IsValid() {
			t.Errorf("%q: got %+v %v", data, req, ok)
		}
	}
}

func httpPacket(host, visitor string) []byte {
	packet := make([]byte, 40)
	packet[0], packet[9], packet[32] = 0x45, protocolTCP, 5<<4
	return append(packet, "GET / HTTP/1.1\r\nHost: "+host+"\r\nCf-Connecting-Ip: "+visitor+"\r\n\r\n"...)
}

func TestTunnelVisitorsShareAConnection(t *testing.T) {
	start := time.Date(2026, 12, 27, 14, 5, 2, 0, time.UTC)
	r, c := testRecorder(start)
	r.tunnels = map[uint64]bool{7: true}
	k := key(protocolTCP, 40000, 80, "10.43.0.9")
	request := func(host, visitor string, sent, received uint64, at time.Time) {
		r.addPacket(packetEvent{Key: k, Value: flowValue{Sent: sent, Received: received}}, httpPacket(host, visitor), at)
	}
	request("a.example.com", "198.51.100.1", 60, 60, start)
	request("a.example.com", "198.51.100.2", 160, 1060, start.Add(time.Second))
	request("b.example.com", "198.51.100.1", 260, 3060, start.Add(2*time.Second))
	c.table[k] = flowValue{Sent: 360, Received: 7060, Flags: flagOpenedHere}
	if got := drain(t, r, start.Add(5*time.Second)); len(got) != 0 {
		t.Fatalf("too early: %+v", got)
	}
	got := map[string]server.NetworkRecord{}
	for _, record := range drain(t, r, start.Add(10*time.Second)) {
		got[record.PublicHost+" "+record.RemoteIP] = record
	}
	// the first one also has the start of the connection
	for name, want := range map[string][2]uint64{
		"a.example.com 198.51.100.1": {1060, 160}, "a.example.com 198.51.100.2": {2000, 100}, "b.example.com 198.51.100.1": {4000, 100},
	} {
		n := got[name]
		if n.Sent != want[0] || n.Received != want[1] || n.Connections != 1 || n.Direction != "in" || !n.Tunnel || n.Local ||
			n.Target != "10.43.0.9" || n.Port != 80 || n.Workload != (server.NetworkWorkload{}) {
			t.Errorf("%s: got %+v", name, n)
		}
	}
	if len(got) != 3 || r.requestsLen != 0 {
		t.Errorf("got %d records, %d requests left", len(got), r.requestsLen)
	}

	// more of the last answer, then someone else in a later minute
	later := start.Add(3 * time.Minute)
	request("a.example.com", "198.51.100.3", 400, 8060, later)
	c.table[k] = flowValue{Sent: 500, Received: 8160, Flags: flagOpenedHere | flagClosed}
	records := drain(t, r, later.Add(time.Second))
	slices.SortFunc(records, func(a, b server.NetworkRecord) int { return int(a.Bucket - b.Bucket) })
	if len(records) != 2 || records[0].RemoteIP != "198.51.100.1" || records[0].Connections != 0 || records[0].Sent != 1000 ||
		records[1].RemoteIP != "198.51.100.3" || records[1].Connections != 1 || records[1].Sent != 100 || records[1].Received != 100 {
		t.Errorf("got %+v", records)
	}
}

func TestTunnelToAServiceOnThisMachine(t *testing.T) {
	now := time.Now()
	r, c := testRecorder(now)
	r.tunnels = map[uint64]bool{7: true}
	r.workloads.known[8] = server.NetworkWorkload{Kind: "service", Name: "web.service"}
	k := key(protocolTCP, 40000, 3000, "192.0.2.10")
	other := key(protocolTCP, 3000, 40000, "192.0.2.10")
	other.Cgroup = 8
	c.table[k] = flowValue{Sent: 100, Received: 50, Flags: flagOpenedHere}
	c.table[other] = flowValue{Sent: 50, Received: 100, Flags: flagOpenedThere}
	r.addPacket(packetEvent{Key: k}, httpPacket("a.example.com", "198.51.100.1"), now)
	drain(t, r, now)
	for _, record := range drain(t, r, now) {
		if record.Workload.Name != "web.service" || record.Tunnel == record.Local {
			t.Errorf("got %+v", record)
		}
	}
}

func TestTunnelToSSH(t *testing.T) {
	now := time.Now()
	r, c := testRecorder(now)
	r.tunnels = map[uint64]bool{7: true}
	r.workloads.known[8] = server.NetworkWorkload{Kind: "service", Name: "ssh.service"}
	other := key(protocolTCP, 22, 40000, "192.0.2.10")
	other.Cgroup = 8
	c.table[key(protocolTCP, 40000, 22, "192.0.2.10")] = flowValue{Sent: 1000, Received: 5000, Flags: flagOpenedHere}
	c.table[other] = flowValue{Sent: 5000, Received: 1000, Flags: flagOpenedThere}
	drain(t, r, now)
	found := false
	for _, record := range drain(t, r, now) {
		found = found || (record.Tunnel && record.Workload.Name == "app.service" && record.Listener.Name == "ssh.service")
	}
	if !found {
		t.Error("what the tunnel connects to is unknown")
	}
}

func TestTunnelWithoutReadableRequests(t *testing.T) {
	r, _ := testRecorder(time.Now())
	k := key(protocolTCP, 40000, 443, "10.43.0.9")
	open := flowValue{Flags: flagOpenedHere, Sent: 500, Received: 5000}
	if r.describe(k, open, nil).Tunnel {
		t.Error("another program's connection is marked as a tunnel's")
	}
	r.tunnels = map[uint64]bool{7: true}
	if got := r.describe(k, open, nil); !got.Tunnel || got.Direction != "out" || got.RemoteIP != netip.MustParseAddr("10.43.0.9").String() {
		t.Errorf("got %+v", got)
	}
}

func TestTunnelConnectionThatWasRefused(t *testing.T) {
	r, _ := testRecorder(time.Now())
	r.tunnels = map[uint64]bool{7: true}
	refused := flowValue{Flags: flagOpenedHere | flagClosed, Sent: 80, Received: 60}
	if r.describe(key(protocolTCP, 40000, 8555, "::1"), refused, nil).Tunnel {
		t.Error("it would be shown as a visitor")
	}
}

func TestCgroupsOf(t *testing.T) {
	proc := t.TempDir()
	for pid, files := range map[string][2]string{
		"12": {"cloudflared\n", "0::/system.slice/cloudflared.service\n"}, "13": {"sshd\n", "0::/system.slice/ssh.service\n"},
		"14": {"cloudflared\n", "1:name=systemd:/x\n0::/kubepods/pod1/2\n"},
	} {
		os.Mkdir(filepath.Join(proc, pid), 0o755)
		os.WriteFile(filepath.Join(proc, pid, "comm"), []byte(files[0]), 0o644)
		os.WriteFile(filepath.Join(proc, pid, "cgroup"), []byte(files[1]), 0o644)
	}
	if got := cgroupsOf(proc, tunnelProcess); !slices.Equal(got, []string{"/system.slice/cloudflared.service", "/kubepods/pod1/2"}) {
		t.Errorf("got %v", got)
	}
}
