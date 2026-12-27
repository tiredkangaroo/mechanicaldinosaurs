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
