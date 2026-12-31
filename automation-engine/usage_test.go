package main

import (
	"context"
	"math"
	"os"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
)

func usageOf(cpu float64) map[string]DeploymentState {
	d := dep("prod", "web", "Running")
	d.Usage = &DeploymentUsage{PodCount: 2, CPUMillicores: cpu, MemoryBytes: cpu * 1000, CPULimitMillicores: 500}
	return map[string]DeploymentState{d.Key(): d}
}

func machineOf(cpu, temp float64) map[string]MachineState {
	return map[string]MachineState{"box": {Name: "box", Online: true, Info: map[string]any{
		"cpu_usage": cpu, "cpu_temp": temp, "memory": uint64(1000), "memory_used": uint64(400),
		"storage_capacity": uint64(9000), "storage_used": uint64(100),
	}}}
}

func TestUsageRecorderAveragesPerMinute(t *testing.T) {
	u := newUsageRecorder()
	minute := mustTime(t, "2026-12-24 10:00")
	u.addDeployments(minute.Add(time.Second), usageOf(100))
	u.addDeployments(minute.Add(41*time.Second), usageOf(200))
	u.addDeployments(minute.Add(61*time.Second), usageOf(900))
	u.addDeployments(minute, map[string]DeploymentState{"prod/off": dep("prod", "off", "Stopped")})

	if len(u.deployments) != 2 {
		t.Fatalf("got %d minutes, want 2 (and none for the deployment without usage)", len(u.deployments))
	}
	s := u.deployments[deploymentMinute{"prod", "web", minute.UTC()}]
	if s == nil || s.cpu.avg() != 150 || s.cpu.max != 200 || s.cpu.n != 2 {
		t.Fatalf("got %+v", s)
	}

	u.addMachines(minute, machineOf(10, -1))
	u.addMachines(minute, map[string]MachineState{"down": {Name: "down", Info: map[string]any{}}})
	if len(u.machines) != 1 {
		t.Fatalf("got %d machines, want only the one that is online", len(u.machines))
	}
	if avg, _ := u.machines[machineMinute{"box", minute.UTC()}].temp.orNull(); avg != nil {
		t.Fatalf("temperature = %v, want null when the daemon can't read it", avg)
	}
}

func TestUsageIsNotACondition(t *testing.T) {
	d := usageOf(1)["prod/web"]
	if _, ok := d.Map()["usage"]; ok {
		t.Fatal("usage should not be visible to conditions and templates")
	}
}

// Needs a database with the console's migrations applied, that may be written to:
// TEST_DATABASE_URL=postgres://… go test ./automation-engine
func TestUsageDatabase(t *testing.T) {
	url := os.Getenv("TEST_DATABASE_URL")
	if url == "" {
		t.Skip("TEST_DATABASE_URL is not set")
	}
	ctx := context.Background()
	testPool, err := pgxpool.New(ctx, url)
	if err != nil {
		t.Fatal(err)
	}
	previous := pool
	pool = testPool
	t.Cleanup(func() { pool = previous; testPool.Close() })
	exec := func(sql string, args ...any) {
		t.Helper()
		if _, err := testPool.Exec(ctx, sql, args...); err != nil {
			t.Fatal(err)
		}
	}
	number := func(sql string, args ...any) float64 {
		t.Helper()
		var v float64
		if err := testPool.QueryRow(ctx, sql, args...).Scan(&v); err != nil {
			t.Fatalf("%s: %v", sql, err)
		}
		return v
	}
	check := func(what string, got, want float64) {
		t.Helper()
		if math.Abs(got-want) > 1e-6 {
			t.Errorf("%s = %v, want %v", what, got, want)
		}
	}
	exec("TRUNCATE console_deploymentusage, console_machineusage, console_deploymentnetworkusage")

	hour := time.Now().UTC().Truncate(time.Hour).Add(-3 * time.Hour)
	u := newUsageRecorder()
	u.addDeployments(hour, usageOf(100))
	u.addDeployments(hour, usageOf(200))
	u.addMachines(hour, machineOf(10, -1))
	u.addMachines(hour.Add(time.Minute), machineOf(40, 50))
	if err := u.flush(ctx, hour.Add(time.Minute)); err != nil {
		t.Fatal(err)
	}
	if len(u.deployments) != 0 || len(u.machines) != 1 {
		t.Fatalf("after the flush: %d deployments and %d machines left, want only the unfinished minute", len(u.deployments), len(u.machines))
	}
	if err := u.flush(ctx, hour.Add(2*time.Minute)); err != nil {
		t.Fatal(err)
	}

	// the engine was restarted in the same minute: both halves count
	again := newUsageRecorder()
	again.addDeployments(hour, usageOf(600))
	if err := again.flush(ctx, hour.Add(time.Minute)); err != nil {
		t.Fatal(err)
	}
	check("merged cpu", number("SELECT cpu_millicores FROM console_deploymentusage WHERE resolution = 60"), 300)
	check("merged peak", number("SELECT cpu_millicores_max FROM console_deploymentusage WHERE resolution = 60"), 600)
	check("merged memory", number("SELECT memory_bytes FROM console_deploymentusage WHERE resolution = 60"), 300000)

	// a second minute with one reading weighs less than the first with three
	again.addDeployments(hour.Add(time.Minute), usageOf(700))
	if err := again.flush(ctx, hour.Add(2*time.Minute)); err != nil {
		t.Fatal(err)
	}
	for range 2 { // rolling up again must not change anything
		if err := rollupUsage(ctx, time.Time{}, time.Time{}); err != nil {
			t.Fatal(err)
		}
	}
	check("hourly rows", number("SELECT count(*) FROM console_deploymentusage WHERE resolution = 3600 AND sampled_at = $1", hour), 1)
	check("hourly cpu", number("SELECT cpu_millicores FROM console_deploymentusage WHERE resolution = 3600"), 400)
	check("hourly peak", number("SELECT cpu_millicores_max FROM console_deploymentusage WHERE resolution = 3600"), 700)
	check("hourly machine cpu", number("SELECT cpu_percent FROM console_machineusage WHERE resolution = 3600"), 25)
	check("hourly temperature", number("SELECT cpu_temp FROM console_machineusage WHERE resolution = 3600"), 50)

	const network = `INSERT INTO console_deploymentnetworkusage (namespace, deployment, resolution, sampled_at, samples,
		bytes_received, bytes_received_max, bytes_sent, bytes_sent_max) VALUES ('prod', 'web', 60, $1, 1, $2, $2, 1, 1)`
	exec(network, hour, 100)
	exec(network, hour.Add(time.Minute), 0)
	exec(network, hour.Add(-7*24*time.Hour), 5)
	exec(network, time.Now().UTC().Truncate(time.Minute), 7) // still being collected
	if err := rollupUsage(ctx, time.Now(), time.Time{}); err != nil {
		t.Fatal(err)
	}
	const hourly = " FROM console_deploymentnetworkusage WHERE resolution = 3600"
	check("network hours", number("SELECT count(*)"+hourly), 2)
	check("network average", number("SELECT bytes_received"+hourly+" AND sampled_at = $1", hour), 50)
	check("network peak", number("SELECT bytes_received_max"+hourly+" AND sampled_at = $1", hour), 100)
	check("network minutes", number("SELECT samples"+hourly+" AND sampled_at = $1", hour), 2)

	// minutes go after a week and hours after 30 days; whole hours stay together
	now := time.Now()
	cutoff := now.UTC().Add(-minuteRetention).Truncate(time.Hour)
	const copyRow = `INSERT INTO console_machineusage (machine, resolution, sampled_at, samples, cpu_percent, cpu_percent_max,
		memory_used_bytes, memory_used_bytes_max, memory_capacity_bytes, storage_used_bytes, storage_capacity_bytes)
		VALUES ('old', $1, $2, 1, 1, 1, 1, 1, 1, 1, 1)`
	exec(copyRow, 60, cutoff.Add(-time.Minute))
	exec(copyRow, 60, cutoff)
	exec(copyRow, 3600, now.Add(-30*24*time.Hour-time.Minute))
	exec(copyRow, 3600, cutoff.Add(-time.Hour))
	if err := pruneUsage(ctx, now); err != nil {
		t.Fatal(err)
	}
	check("network minutes kept", number("SELECT count(*) FROM console_deploymentnetworkusage WHERE resolution = 60"), 3)
	check("minutes kept", number("SELECT count(*) FROM console_machineusage WHERE machine = 'old' AND resolution = 60"), 1)
	check("hours kept", number("SELECT count(*) FROM console_machineusage WHERE machine = 'old' AND resolution = 3600"), 1)

	// a failed write is kept and tried again, until it is too old
	exec("ALTER TABLE console_machineusage RENAME TO usage_gone")
	retry := newUsageRecorder()
	retry.addMachines(hour, machineOf(1, 1))
	failed := retry.flush(ctx, hour.Add(time.Minute))
	exec("ALTER TABLE usage_gone RENAME TO console_machineusage")
	if failed == nil || len(retry.machines) != 1 {
		t.Fatalf("got error %v with %d minutes kept, want an error and 1", failed, len(retry.machines))
	}
	if err := retry.flush(ctx, hour.Add(usageRetryFor+time.Minute)); err != nil || len(retry.machines) != 0 {
		t.Fatalf("got error %v with %d minutes kept, want the old one dropped", err, len(retry.machines))
	}
}
