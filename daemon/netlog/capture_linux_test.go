package netlog

import (
	"context"
	"crypto/tls"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

// Loads the programs into the running kernel, so it needs root and the internet:
// go test -c ./daemon/netlog && sudo NETLOG_KERNEL_TEST=1 ./netlog.test -test.run Kernel -test.v
// It adds a firewall rule for an address that nobody has, and removes it again.
func TestKernel(t *testing.T) {
	if os.Getenv("NETLOG_KERNEL_TEST") == "" {
		t.Skip("NETLOG_KERNEL_TEST is not set")
	}
	c, err := openCapture()
	if err != nil {
		t.Fatalf("%+v", err)
	}
	defer c.Close()
	r := newRecorder(c, newWorkloads(cgroupRoot, kubeletPodLogs), time.Now())
	go r.readNames()

	// from this process, over TLS
	transport := &http.Transport{TLSClientConfig: &tls.Config{}, DisableKeepAlives: true}
	resp, err := (&http.Client{Transport: transport, Timeout: 20 * time.Second}).Get("https://example.com/")
	if err != nil {
		t.Fatal(err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()

	// from a service, which is gone right after
	if out, err := exec.Command("systemd-run", "--wait", "--unit=netlog-test", "curl", "-sS", "-m", "20", "-o", "/dev/null", "http://example.org/").CombinedOutput(); err != nil {
		t.Logf("systemd-run: %v %s", err, out)
	}

	// incoming, over IPv6 loopback
	listener, err := net.Listen("tcp", "[::1]:0")
	if err != nil {
		t.Fatal(err)
	}
	go func() {
		conn, err := listener.Accept()
		if err == nil {
			io.Copy(conn, conn)
			conn.Close()
		}
	}()
	conn, err := (&net.Dialer{}).DialContext(context.Background(), "tcp", listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	conn.Write(make([]byte, 5000))
	conn.(*net.TCPConn).CloseWrite()
	io.Copy(io.Discard, conn)
	conn.Close()

	testTunnel(t, r)
	time.Sleep(200 * time.Millisecond)

	for range 2 {
		if err := r.drain(time.Now()); err != nil {
			t.Fatal(err)
		}
	}
	records := r.Read(server.NetworkLogReq{}).Records
	find := func(what string, match func(server.NetworkRecord) bool) {
		t.Helper()
		for _, record := range records {
			if match(record) {
				t.Logf("%s: %+v", what, record)
				return
			}
		}
		t.Errorf("%s: not recorded", what)
	}
	port := uint16(listener.Addr().(*net.TCPAddr).Port)
	find("tls", func(n server.NetworkRecord) bool {
		return n.RemoteHost == "example.com" && n.Port == 443 && n.Direction == "out" && n.Connections == 1 &&
			!n.Local && n.Received > uint64(len(body)) && n.Sent > 0 && (n.Workload.Name != "" || n.Workload.Detail != "")
	})
	find("service", func(n server.NetworkRecord) bool {
		return n.RemoteHost == "example.org" && n.Port == 80 && n.Direction == "out" && n.Workload.Name == "netlog-test.service"
	})
	find("incoming", func(n server.NetworkRecord) bool {
		return n.Port == port && n.Direction == "in" && n.Local && n.RemoteIP == "::1" && n.Sent > 5000 && n.Received > 5000
	})
	find("outgoing", func(n server.NetworkRecord) bool { return n.Port == port && n.Direction == "out" && n.Local })
	for _, visitor := range []string{"198.51.100.21", "2001:db8::22"} {
		find("visitor "+visitor, func(n server.NetworkRecord) bool {
			return n.Tunnel && n.RemoteIP == visitor && n.PublicHost == "app.example.com" && n.Target == tunnelTarget && n.Port == 80 &&
				n.Connections == 1 && n.Sent > 20000 && n.Sent < 30000 && n.Received > 100 && n.Received < 5000
		})
	}
	for _, record := range records {
		// the first, unwatched connection is one ordinary row with both directions
		if (record.RemoteIP == tunnelTarget && (record.Sent == 0 || record.Received < 20000)) || (record.PublicHost != "" && record.RemoteIP == "198.51.100.23") {
			t.Errorf("redirected connection in more than one row, or not from a tunnel: %+v", record)
		}
	}
	find("redirected", func(n server.NetworkRecord) bool {
		return n.RemoteIP == tunnelTarget && n.Port == 80 && n.Direction == "out" && n.Connections == 1 && n.Sent > 100 && n.Received > 20000
	})
	if t.Failed() {
		for _, record := range records {
			t.Logf("%+v", record)
		}
	}
	for _, record := range records {
		if time.Since(time.UnixMilli(record.FirstSeen)).Abs() > time.Minute || strings.Contains(record.RemoteHost, " ") {
			t.Errorf("implausible: %+v", record)
		}
	}
}

const tunnelTarget = "198.51.100.80"

// testTunnel requests something like cloudflared does: for one visitor after the other over
// the same connection, to an address that is redirected like that of a Kubernetes service.
func testTunnel(t *testing.T, r *Recorder) {
	outside, err := net.Dial("udp", "192.0.2.1:9") // sends nothing
	if err != nil {
		t.Fatal(err)
	}
	own := outside.LocalAddr().(*net.UDPAddr).IP.String()
	outside.Close()
	listener, err := net.Listen("tcp4", own+":0")
	if err != nil {
		t.Fatal(err)
	}
	server := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.Write(make([]byte, 20000)) })}
	go server.Serve(listener)
	defer server.Close()

	rule := []string{"OUTPUT", "-t", "nat", "-d", tunnelTarget, "-p", "tcp", "--dport", "80", "-j", "DNAT", "--to-destination", listener.Addr().String()}
	if out, err := exec.Command("iptables", append([]string{"-I"}, rule...)...).CombinedOutput(); err != nil {
		t.Fatalf("iptables: %v %s", err, out)
	}
	defer exec.Command("iptables", append([]string{"-D"}, rule...)...).Run()

	client := &http.Client{Transport: &http.Transport{}, Timeout: 20 * time.Second}
	get := func(visitor string) {
		req, _ := http.NewRequest("GET", "http://"+tunnelTarget+"/path", nil)
		req.Host = "app.example.com"
		req.Header.Set("Cf-Connecting-Ip", visitor)
		resp, err := client.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		io.Copy(io.Discard, resp.Body)
		resp.Body.Close()
	}
	// this process isn't cloudflared, so nothing of a request is looked at until it's said to be one
	id, ok := cgroupID(cgroupRoot + ownCgroup(t))
	if !ok {
		t.Fatal("no control group")
	}
	get("198.51.100.23")
	client.CloseIdleConnections()
	tunnels := map[uint64]bool{id: true}
	if err := r.capture.watchTunnels(tunnels); err != nil {
		t.Fatal(err)
	}
	get("198.51.100.21")
	get("2001:db8::22")
	client.CloseIdleConnections()
}

func ownCgroup(t *testing.T) string {
	data, err := os.ReadFile("/proc/self/cgroup")
	if err != nil {
		t.Fatal(err)
	}
	for line := range strings.Lines(string(data)) {
		if path, ok := strings.CutPrefix(strings.TrimSpace(line), "0::"); ok {
			return path
		}
	}
	t.Fatal("no cgroup v2")
	return ""
}
