package main

import (
	"context"
	"errors"
	"os"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

func stubWorkloads(t *testing.T, answer func() (*clusterWorkloads, error)) {
	previous := fetchNetworkWorkloads
	fetchNetworkWorkloads = answer
	t.Cleanup(func() { fetchNetworkWorkloads = previous })
}

func podRecord(uid string) server.NetworkRecord {
	return server.NetworkRecord{
		Workload:  server.NetworkWorkload{Kind: "pod", Namespace: "prod", Name: "web-abc-x1", PodUID: uid},
		Direction: "out", Protocol: "tcp", RemoteHost: "example.com", RemoteIP: "198.51.100.1", Port: 443,
	}
}

func TestClusterNames(t *testing.T) {
	calls := 0
	answer := &clusterWorkloads{
		Pods:     []podOwner{{UID: "u1", Kind: "deployment", Namespace: "prod", Name: "web", IP: "10.42.0.5"}},
		Services: []clusterService{{Namespace: "prod", Name: "redis", IP: "10.43.0.9"}},
	}
	stubWorkloads(t, func() (*clusterWorkloads, error) {
		calls++
		if answer == nil {
			return nil, errors.New("console is down")
		}
		return answer, nil
	})
	var c clusterNames
	now := time.Now()
	c.refresh(now)
	if e := c.entry("box", podRecord("u1")); e.kind != "deployment" || e.name != "web" || e.Local || e.RemoteHost != "example.com" {
		t.Errorf("got %+v", e)
	}
	for ip, name := range map[string]string{"10.42.0.5": "web.prod", "10.43.0.9": "redis.prod"} {
		if e := c.entry("box", server.NetworkRecord{RemoteIP: ip}); e.RemoteHost != name || !e.Local {
			t.Errorf("%s: got %+v", ip, e)
		}
	}
	if e := c.entry("box", server.NetworkRecord{RemoteIP: "10.43.0.77", RemoteHost: "x.prod.svc.cluster.local"}); !e.Local {
		t.Error("a cluster name is not local")
	}

	c.refresh(now.Add(time.Second))
	if calls != 1 {
		t.Errorf("asked %d times within a poll", calls)
	}
	// a new pod is looked up in the next poll, and one that is gone keeps its deployment
	answer = &clusterWorkloads{Pods: []podOwner{{UID: "u2", Kind: "pod", Namespace: "prod", Name: "job-1"}}}
	c.refresh(now.Add(networkPollInterval))
	if e := c.entry("box", podRecord("u2")); calls != 2 || e.kind != "pod" || e.name != "job-1" {
		t.Errorf("after %d calls: got %+v", calls, e)
	}
	if e := c.entry("box", podRecord("u1")); e.name != "web" {
		t.Errorf("forgot the deployment: %+v", e)
	}
	if e := c.entry("box", server.NetworkRecord{RemoteIP: "10.42.0.5"}); e.RemoteHost != "" {
		t.Errorf("an address that is no longer in use still has a name: %+v", e)
	}
	// without the console, what the daemon knows is used
	answer = nil
	c.refresh(now.Add(time.Hour))
	if e := c.entry("box", podRecord("u3")); e.kind != "pod" || e.name != "web-abc-x1" {
		t.Errorf("got %+v", e)
	}
}

func TestNetworkEntryKey(t *testing.T) {
	base := networkEntry{NetworkRecord: podRecord("u1"), kind: "deployment", name: "web"}
	base.Bucket = 1798380300
	more := base
	more.Sent, more.Connections, more.LastSeen = 10, 5, 99
	if base.key("box") != more.key("box") {
		t.Error("counts change the key")
	}
	seen := map[[16]byte]string{base.key("box"): "base", base.key("other"): "machine"}
	for name, change := range map[string]func(*networkEntry){
		"bucket": func(e *networkEntry) { e.Bucket += 60 }, "port": func(e *networkEntry) { e.Port++ },
		"direction": func(e *networkEntry) { e.Direction = "in" }, "ip": func(e *networkEntry) { e.RemoteIP = "198.51.100.2" },
		"host": func(e *networkEntry) { e.RemoteHost = "" }, "ongoing": func(e *networkEntry) { e.Ongoing = true },
		"name": func(e *networkEntry) { e.name = "web2" }, "detail": func(e *networkEntry) { e.Workload.Detail = "x" },
		"public host": func(e *networkEntry) { e.PublicHost = "a.example.com" }, "tunnel": func(e *networkEntry) { e.Tunnel = true },
	} {
		e := base
		change(&e)
		if other, ok := seen[e.key("box")]; ok {
			t.Errorf("%s has the same key as %s", name, other)
		}
		seen[e.key("box")] = name
	}
}

func TestMergeEntries(t *testing.T) {
	entry := func(port uint16, count uint64, first, last int64) networkEntry {
		e := networkEntry{NetworkRecord: podRecord("u1"), kind: kindDeployment, name: "web"}
		e.Port, e.Connections, e.Sent, e.Received, e.FirstSeen, e.LastSeen = port, count, 10*count, 100*count, first, last
		return e
	}
	rows := mergeEntries("box", []networkEntry{entry(443, 1, 20, 30), entry(80, 5, 1, 2), entry(443, 2, 10, 25), entry(443, 0, 40, 50)})
	if len(rows) != 2 {
		t.Fatalf("got %d rows, want 2", len(rows))
	}
	for _, want := range []networkEntry{entry(443, 3, 10, 50), entry(80, 5, 1, 2)} {
		if got := rows[want.key("box")]; got != want {
			t.Errorf("got %+v, want %+v", got, want)
		}
	}
}

func TestTrafficMinutes(t *testing.T) {
	now := mustTime(t, "2026-12-24 10:05").UTC()
	entry := func(change func(*networkEntry)) networkEntry {
		e := networkEntry{NetworkRecord: podRecord("u1"), kind: kindDeployment, namespace: "prod", name: "web"}
		e.Sent, e.Received, e.LastSeen = 10, 100, now.Add(-time.Minute).UnixMilli()
		if change != nil {
			change(&e)
		}
		return e
	}
	minutes := trafficMinutes{}
	minutes.add(entry(nil), now)
	minutes.add(entry(func(e *networkEntry) { e.Direction = "in" }), now)
	minutes.add(entry(func(e *networkEntry) { e.LastSeen = now.Add(time.Hour).UnixMilli() }), now) // a wrong clock
	for _, change := range []func(*networkEntry){
		func(e *networkEntry) { e.kind = "service" },
		func(e *networkEntry) { e.Workload.PodUID = "" },
		func(e *networkEntry) { e.Tunnel, e.Direction = true, server.NetworkIn },
		func(e *networkEntry) { e.RemoteIP = "127.0.0.1" },
		func(e *networkEntry) { e.RemoteIP = "::ffff:127.0.0.1" },
	} {
		minutes.add(entry(change), now)
	}
	web := func(at time.Time) traffic { return minutes[deploymentMinute{"prod", "web", at}] }
	if len(minutes) != 2 || web(now.Add(-time.Minute)) != (traffic{200, 20}) || web(now) != (traffic{100, 10}) {
		t.Errorf("got %+v", minutes)
	}
}

func TestIdleDeployments(t *testing.T) {
	pods := []podOwner{
		{UID: "u1", Kind: "deployment", Namespace: "prod", Name: "web"},
		{UID: "u2", Kind: "pod", Namespace: "prod", Name: "job"},
		{UID: "u3", Kind: "deployment", Namespace: "prod", Name: "elsewhere"},
	}
	stubWorkloads(t, func() (*clusterWorkloads, error) { return &clusterWorkloads{Pods: pods}, nil })
	var n networkCollector
	now := mustTime(t, "2026-12-24 10:05").UTC()
	n.names.refresh(now)
	n.sawPods("box", []server.NetworkRecord{podRecord("u1"), podRecord("u2")})

	minutes := trafficMinutes{}
	at := n.addIdle("box", minutes, now.Add(5*time.Second))
	if _, ok := minutes[deploymentMinute{"prod", "web", now}]; !ok || len(minutes) != 1 || !at.Equal(now) {
		t.Fatalf("got %+v at %v, want only the deployment that is on this machine", minutes, at)
	}
	n.seen["box"].idleAt = at
	if again := n.addIdle("box", minutes, now.Add(15*time.Second)); !again.IsZero() {
		t.Errorf("recorded the same minute twice")
	}
	// polls a little over a minute apart can skip a minute, but a long gap stays one
	for gap, want := range map[time.Duration]int{2 * time.Minute: 2, time.Hour: 1} {
		minutes = trafficMinutes{}
		n.addIdle("box", minutes, now.Add(gap))
		if _, ok := minutes[deploymentMinute{"prod", "web", now.Add(gap)}]; !ok || len(minutes) != want {
			t.Errorf("after %v: got %+v, want %d minutes", gap, minutes, want)
		}
	}
	pods = pods[1:] // scaled to zero
	n.names.refresh(now.Add(2 * networkPollInterval))
	minutes = trafficMinutes{}
	n.addIdle("box", minutes, now.Add(2*networkPollInterval))
	if len(minutes) != 0 {
		t.Errorf("got %+v without pods", minutes)
	}
}

// Needs a database like TestUsageDatabase does.
func TestNetworkLogDatabase(t *testing.T) {
	url := os.Getenv("TEST_DATABASE_URL")
	if url == "" {
		t.Skip("TEST_DATABASE_URL is not set")
	}
	ctx := context.Background()
	testPool, err := pgxpool.New(ctx, url)
	if err != nil {
		t.Fatal(err)
	}
	previousPool, previousCall := pool, callNetworkLog
	pool = testPool
	t.Cleanup(func() { pool, callNetworkLog = previousPool, previousCall; testPool.Close() })
	stubWorkloads(t, func() (*clusterWorkloads, error) {
		return &clusterWorkloads{Pods: []podOwner{{UID: "u1", Kind: "deployment", Namespace: "prod", Name: "web"}}}, nil
	})
	if _, err := testPool.Exec(ctx, "TRUNCATE console_networklogentry, console_networklogcollector, console_deploymentnetworkusage"); err != nil {
		t.Fatal(err)
	}
	check := func(what, sql, want string) {
		t.Helper()
		var got string
		if err := testPool.QueryRow(ctx, "SELECT ("+sql+")::text").Scan(&got); err != nil || got != want {
			t.Errorf("%s = %q, want %q (%v)", what, got, want, err)
		}
	}

	record := podRecord("u1")
	record.Bucket, record.Connections, record.Sent, record.Received = 1798380300, 2, 100, 1<<40
	record.FirstSeen, record.LastSeen = 1798380302000, 1798380310000
	visitor := record // through a tunnel, from an unknown address
	visitor.Tunnel, visitor.Direction, visitor.RemoteIP, visitor.RemoteHost = true, "in", "", ""
	visitor.PublicHost, visitor.Target = "app.example.com", "10.43.0.9"
	v6 := record
	v6.RemoteIP, v6.Direction = "2001:db8::1", "in"
	var asked []server.NetworkLogReq
	answers := []func() (*server.NetworkLog, error){
		func() (*server.NetworkLog, error) {
			return &server.NetworkLog{Boot: "b1", Next: 3, More: true, Records: []server.NetworkRecord{record, v6, visitor}}, nil
		},
		func() (*server.NetworkLog, error) {
			later := record
			later.Connections, later.Sent, later.Received = 0, 5, 1
			later.FirstSeen, later.LastSeen = later.FirstSeen+500, later.LastSeen+4000
			last := later // of the same row, in the same answer
			last.Sent, last.Received, last.LastSeen = 6, 0, record.LastSeen+9000
			return &server.NetworkLog{Boot: "b1", Next: 4, Dropped: 7, Records: []server.NetworkRecord{later, last}}, nil
		},
		func() (*server.NetworkLog, error) { return nil, errors.New("connection refused") },
		func() (*server.NetworkLog, error) {
			return nil, errors.New("request failed with status 404 and no error message")
		},
		func() (*server.NetworkLog, error) { return &server.NetworkLog{Problem: "no cgroup v2"}, nil },
		func() (*server.NetworkLog, error) {
			bad := record
			bad.RemoteIP = "not an address"
			return &server.NetworkLog{Boot: "b2", Next: 9, Records: []server.NetworkRecord{record, bad}}, nil
		},
		func() (*server.NetworkLog, error) { return &server.NetworkLog{Boot: "b2", Next: 9, Dropped: 7}, nil },
	}
	callNetworkLog = func(_ Machine, req server.NetworkLogReq) (*server.NetworkLog, error) {
		asked = append(asked, req)
		answer := answers[0]
		answers = answers[1:]
		return answer()
	}
	var n networkCollector
	box := Machine{Name: "box"}
	collect := func(wantError bool) {
		t.Helper()
		if err := n.collect(ctx, box); (err != nil) != wantError {
			t.Fatalf("got error %v", err)
		}
	}
	const status = "SELECT status || ' ' || boot || ' ' || position || ' ' || dropped FROM console_networklogcollector"

	collect(false)
	if len(asked) != 2 || asked[1] != (server.NetworkLogReq{Boot: "b1", After: 3}) {
		t.Fatalf("asked %+v, want a second time because there was more", asked)
	}
	check("rows", "SELECT count(*) FROM console_networklogentry", "3")
	check("visitor", "SELECT public_host || ' ' || name FROM console_networklogentry WHERE tunnel AND remote_ip IS NULL", "app.example.com web")
	check("added up", `SELECT connections || ' ' || bytes_sent || ' ' || bytes_received || ' ' || kind || ' ' || name || ' ' ||
		extract(epoch FROM first_seen)::bigint || ' ' || extract(epoch FROM last_seen)::bigint
		FROM console_networklogentry WHERE NOT incoming`, "2 111 1099511627777 deployment web 1798380302 1798380319")
	check("position", status, "recording b1 4 7")
	// the visitor's requests aren't counted again; the idle row of now is empty
	check("traffic", "SELECT string_agg(bytes_sent || ' ' || bytes_received || ' ' || samples, ', ' ORDER BY sampled_at) FROM console_deploymentnetworkusage",
		"211 2199023255553 1, 0 0 1")
	check("dropped at", "SELECT dropped_at IS NOT NULL FROM console_networklogcollector", "true")

	collect(false)
	check("offline keeps the position", status, "offline b1 4 7")
	collect(false)
	check("outdated", status, "outdated b1 4 7")
	collect(false)
	check("unsupported", status, "unsupported b1 4 7")

	collect(true) // nothing of a failed answer may stay, or it would be counted twice
	check("still added up once", "SELECT connections FROM console_networklogentry WHERE NOT incoming", "2")
	check("traffic after a failure", "SELECT sum(bytes_sent) FROM console_deploymentnetworkusage", "211")
	check("position after a failure", status, "unsupported b1 4 7")
	collect(false)
	if last := asked[len(asked)-1]; last != (server.NetworkLogReq{Boot: "b1", After: 4}) {
		t.Errorf("asked %+v", last)
	}
	check("after a restart", status, "recording b2 9 7")
	check("dropped again", "SELECT dropped_at > now() - interval '1 minute' FROM console_networklogcollector", "true")
}
