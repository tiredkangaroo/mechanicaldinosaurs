package main

import (
	"cmp"
	"context"
	"fmt"
	"log/slog"
	"math"
	"sync"
	"time"

	"github.com/jackc/pgx/v5"
)

// The watchers already read every deployment's and machine's resource usage, so the engine
// also records it for the console's usage charts: one averaged row a minute each, rolled up
// into hourly rows. The tables are DeploymentUsage and MachineUsage in console/models.py.
// DeploymentNetworkUsage is written by the network log (netlog.go), but rolled up here.

const (
	minuteResolution = 60   // seconds a row covers
	hourResolution   = 3600 // seconds a row covers

	minuteRetention = 7 * 24 * time.Hour
	hourRetention   = 30 * 24 * time.Hour

	// how long minutes that could not be written are kept to try again. The regular
	// rollup looks further back than this, so late rows still reach the hourly ones.
	usageRetryFor = time.Hour
	rollupWindow  = 2 * time.Hour
	rollupEvery   = 10 * time.Minute
	// a machine that was offline still has its traffic of that time
	networkRollupWindow = 24 * time.Hour
)

// DeploymentUsage is a deployment's usage summed over its pods, as the console reports it.
type DeploymentUsage struct {
	PodCount             float64 `json:"pod_count"`
	CPUMillicores        float64 `json:"cpu_millicores"`
	MemoryBytes          float64 `json:"memory_bytes"`
	CPURequestMillicores float64 `json:"cpu_request_millicores"`
	CPULimitMillicores   float64 `json:"cpu_limit_millicores"`
	MemoryRequestBytes   float64 `json:"memory_request_bytes"`
	MemoryLimitBytes     float64 `json:"memory_limit_bytes"`
}

// stat averages readings and remembers the highest.
type stat struct {
	sum, max float64
	n        int
}

func (s *stat) add(v float64) {
	if s.n == 0 || v > s.max {
		s.max = v
	}
	s.sum += v
	s.n++
}

func (s stat) avg() float64 {
	if s.n == 0 {
		return 0
	}
	return s.sum / float64(s.n)
}

// orNull returns the average and maximum, or nulls if there were no readings.
func (s stat) orNull() (avg, max any) {
	if s.n == 0 {
		return nil, nil
	}
	return s.avg(), s.max
}

func wholeBytes(v float64) int64 { return int64(math.Round(v)) }

type deploymentMinute struct {
	namespace, deployment string
	at                    time.Time
}

func (a deploymentMinute) compare(b deploymentMinute) int {
	return cmp.Or(cmp.Compare(a.namespace, b.namespace), cmp.Compare(a.deployment, b.deployment), a.at.Compare(b.at))
}

type deploymentStats struct {
	pods, cpu, memory, cpuRequest, cpuLimit, memoryRequest, memoryLimit stat
}

type machineMinute struct {
	machine string
	at      time.Time
}

type machineStats struct {
	cpu, temp, memory, memoryCapacity, storage, storageCapacity stat
}

// usageRecorder collects readings per minute until they are written to the database.
type usageRecorder struct {
	mu          sync.Mutex
	deployments map[deploymentMinute]*deploymentStats
	machines    map[machineMinute]*machineStats
}

var usage = newUsageRecorder()

func newUsageRecorder() *usageRecorder {
	return &usageRecorder{
		deployments: map[deploymentMinute]*deploymentStats{},
		machines:    map[machineMinute]*machineStats{},
	}
}

// addDeployments adds one reading. Deployments whose usage is unknown are left out, so
// they show up as a gap instead of zero.
func (u *usageRecorder) addDeployments(now time.Time, deployments map[string]DeploymentState) {
	u.mu.Lock()
	defer u.mu.Unlock()
	for _, d := range deployments {
		if d.Usage == nil {
			continue
		}
		key := deploymentMinute{d.Namespace, d.Deployment, now.UTC().Truncate(time.Minute)}
		s := u.deployments[key]
		if s == nil {
			s = &deploymentStats{}
			u.deployments[key] = s
		}
		s.pods.add(d.Usage.PodCount)
		s.cpu.add(d.Usage.CPUMillicores)
		s.memory.add(d.Usage.MemoryBytes)
		s.cpuRequest.add(d.Usage.CPURequestMillicores)
		s.cpuLimit.add(d.Usage.CPULimitMillicores)
		s.memoryRequest.add(d.Usage.MemoryRequestBytes)
		s.memoryLimit.add(d.Usage.MemoryLimitBytes)
	}
}

// addMachines adds one reading. Machines that can't be reached are left out.
func (u *usageRecorder) addMachines(now time.Time, machines map[string]MachineState) {
	u.mu.Lock()
	defer u.mu.Unlock()
	for _, m := range machines {
		if !m.Online {
			continue
		}
		key := machineMinute{m.Name, now.UTC().Truncate(time.Minute)}
		s := u.machines[key]
		if s == nil {
			s = &machineStats{}
			u.machines[key] = s
		}
		add := func(to *stat, metric string) {
			if v, ok := m.Metric(metric); ok {
				to.add(v)
			}
		}
		add(&s.cpu, "cpu_usage")
		add(&s.memory, "memory_used")
		add(&s.memoryCapacity, "memory")
		add(&s.storage, "storage_used")
		add(&s.storageCapacity, "storage_capacity")
		// the daemon reports -1 when it can't read a temperature
		if temp, ok := m.Metric("cpu_temp"); ok && temp != -1 {
			s.temp.add(temp)
		}
	}
}

// run writes finished minutes, rolls them up and deletes old rows until ctx is done. It has
// its own goroutine so that a slow database never delays the watchers.
func (u *usageRecorder) run(ctx context.Context) {
	lastRollup := time.Time{}
	loop(ctx, time.Minute, func() {
		now := time.Now()
		if err := u.flush(ctx, now); err != nil {
			slog.Warn("could not record resource usage, will try again", "error", err)
			return
		}
		if now.Sub(lastRollup) < rollupEvery {
			return
		}
		// the first time, roll up everything there is, in case the engine stopped
		// between writing minutes and rolling them up
		since, networkSince := time.Time{}, time.Time{}
		if !lastRollup.IsZero() {
			since, networkSince = now.Add(-rollupWindow), now.Add(-networkRollupWindow)
		}
		if err := rollupUsage(ctx, since, networkSince); err != nil {
			slog.Warn("could not roll up resource usage, will try again", "error", err)
			return
		}
		if err := pruneUsage(ctx, now); err != nil {
			slog.Warn("could not delete old resource usage, will try again", "error", err)
			return
		}
		lastRollup = now
	})
}

// The conflict clauses merge the two halves of a minute in which the engine was restarted.
const insertDeploymentUsage = `
INSERT INTO console_deploymentusage AS u (
	namespace, deployment, resolution, sampled_at, samples, pod_count,
	cpu_millicores, cpu_millicores_max, memory_bytes, memory_bytes_max,
	cpu_request_millicores, cpu_limit_millicores, memory_request_bytes, memory_limit_bytes
) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)
ON CONFLICT (namespace, deployment, resolution, sampled_at) DO UPDATE SET
	samples = u.samples + excluded.samples,
	pod_count = (u.pod_count * u.samples + excluded.pod_count * excluded.samples) / (u.samples + excluded.samples),
	cpu_millicores = (u.cpu_millicores * u.samples + excluded.cpu_millicores * excluded.samples) / (u.samples + excluded.samples),
	cpu_millicores_max = greatest(u.cpu_millicores_max, excluded.cpu_millicores_max),
	memory_bytes = (u.memory_bytes::numeric * u.samples + excluded.memory_bytes::numeric * excluded.samples) / (u.samples + excluded.samples),
	memory_bytes_max = greatest(u.memory_bytes_max, excluded.memory_bytes_max),
	cpu_request_millicores = excluded.cpu_request_millicores,
	cpu_limit_millicores = excluded.cpu_limit_millicores,
	memory_request_bytes = excluded.memory_request_bytes,
	memory_limit_bytes = excluded.memory_limit_bytes`

const insertMachineUsage = `
INSERT INTO console_machineusage AS u (
	machine, resolution, sampled_at, samples, cpu_percent, cpu_percent_max, cpu_temp, cpu_temp_max,
	memory_used_bytes, memory_used_bytes_max, memory_capacity_bytes, storage_used_bytes, storage_capacity_bytes
) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
ON CONFLICT (machine, resolution, sampled_at) DO UPDATE SET
	samples = u.samples + excluded.samples,
	cpu_percent = (u.cpu_percent * u.samples + excluded.cpu_percent * excluded.samples) / (u.samples + excluded.samples),
	cpu_percent_max = greatest(u.cpu_percent_max, excluded.cpu_percent_max),
	cpu_temp = coalesce((u.cpu_temp * u.samples + excluded.cpu_temp * excluded.samples) / (u.samples + excluded.samples), u.cpu_temp, excluded.cpu_temp),
	cpu_temp_max = greatest(u.cpu_temp_max, excluded.cpu_temp_max),
	memory_used_bytes = (u.memory_used_bytes::numeric * u.samples + excluded.memory_used_bytes::numeric * excluded.samples) / (u.samples + excluded.samples),
	memory_used_bytes_max = greatest(u.memory_used_bytes_max, excluded.memory_used_bytes_max),
	memory_capacity_bytes = excluded.memory_capacity_bytes,
	storage_used_bytes = excluded.storage_used_bytes,
	storage_capacity_bytes = excluded.storage_capacity_bytes`

// flush writes every minute that has ended. If that fails they are kept for the next flush,
// until they are older than usageRetryFor.
func (u *usageRecorder) flush(ctx context.Context, now time.Time) error {
	currentMinute := now.UTC().Truncate(time.Minute)
	batch := &pgx.Batch{}
	var writtenDeployments []deploymentMinute
	var writtenMachines []machineMinute

	u.mu.Lock()
	for key, s := range u.deployments {
		if !key.at.Before(currentMinute) {
			continue // still collecting
		}
		if now.Sub(key.at) > usageRetryFor {
			delete(u.deployments, key)
			continue
		}
		batch.Queue(insertDeploymentUsage,
			key.namespace, key.deployment, minuteResolution, key.at, s.cpu.n, s.pods.avg(),
			s.cpu.avg(), s.cpu.max, wholeBytes(s.memory.avg()), wholeBytes(s.memory.max),
			s.cpuRequest.avg(), s.cpuLimit.avg(), wholeBytes(s.memoryRequest.avg()), wholeBytes(s.memoryLimit.avg()))
		writtenDeployments = append(writtenDeployments, key)
	}
	for key, s := range u.machines {
		if !key.at.Before(currentMinute) {
			continue
		}
		if now.Sub(key.at) > usageRetryFor || s.cpu.n == 0 {
			delete(u.machines, key)
			continue
		}
		temp, tempMax := s.temp.orNull()
		batch.Queue(insertMachineUsage,
			key.machine, minuteResolution, key.at, s.cpu.n, s.cpu.avg(), s.cpu.max, temp, tempMax,
			wholeBytes(s.memory.avg()), wholeBytes(s.memory.max), wholeBytes(s.memoryCapacity.avg()),
			wholeBytes(s.storage.avg()), wholeBytes(s.storageCapacity.avg()))
		writtenMachines = append(writtenMachines, key)
	}
	u.mu.Unlock()

	if batch.Len() == 0 {
		return nil
	}
	if err := inUsageTx(ctx, func(ctx context.Context, tx pgx.Tx) error {
		return tx.SendBatch(ctx, batch).Close()
	}); err != nil {
		return err
	}

	// ended minutes get no more readings, so nothing was added to these in the meantime
	u.mu.Lock()
	defer u.mu.Unlock()
	for _, key := range writtenDeployments {
		delete(u.deployments, key)
	}
	for _, key := range writtenMachines {
		delete(u.machines, key)
	}
	return nil
}

func inUsageTx(ctx context.Context, fn func(context.Context, pgx.Tx) error) error {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	return pgx.BeginFunc(ctx, pool, func(tx pgx.Tx) error { return fn(ctx, tx) })
}

const rollupDeploymentUsage = `
INSERT INTO console_deploymentusage (
	namespace, deployment, resolution, sampled_at, samples, pod_count,
	cpu_millicores, cpu_millicores_max, memory_bytes, memory_bytes_max,
	cpu_request_millicores, cpu_limit_millicores, memory_request_bytes, memory_limit_bytes
)
SELECT namespace, deployment, $1, date_trunc('hour', sampled_at, 'UTC'), sum(samples),
	sum(pod_count * samples) / sum(samples),
	sum(cpu_millicores * samples) / sum(samples), max(cpu_millicores_max),
	sum(memory_bytes::numeric * samples) / sum(samples), max(memory_bytes_max),
	avg(cpu_request_millicores), avg(cpu_limit_millicores), avg(memory_request_bytes), avg(memory_limit_bytes)
FROM console_deploymentusage
WHERE resolution = $2 AND sampled_at >= $3
GROUP BY 1, 2, 4
ON CONFLICT (namespace, deployment, resolution, sampled_at) DO UPDATE SET
	samples = excluded.samples, pod_count = excluded.pod_count,
	cpu_millicores = excluded.cpu_millicores, cpu_millicores_max = excluded.cpu_millicores_max,
	memory_bytes = excluded.memory_bytes, memory_bytes_max = excluded.memory_bytes_max,
	cpu_request_millicores = excluded.cpu_request_millicores, cpu_limit_millicores = excluded.cpu_limit_millicores,
	memory_request_bytes = excluded.memory_request_bytes, memory_limit_bytes = excluded.memory_limit_bytes`

const rollupMachineUsage = `
INSERT INTO console_machineusage (
	machine, resolution, sampled_at, samples, cpu_percent, cpu_percent_max, cpu_temp, cpu_temp_max,
	memory_used_bytes, memory_used_bytes_max, memory_capacity_bytes, storage_used_bytes, storage_capacity_bytes
)
SELECT machine, $1, date_trunc('hour', sampled_at, 'UTC'), sum(samples),
	sum(cpu_percent * samples) / sum(samples), max(cpu_percent_max),
	sum(cpu_temp * samples) / nullif(sum(samples) FILTER (WHERE cpu_temp IS NOT NULL), 0), max(cpu_temp_max),
	sum(memory_used_bytes::numeric * samples) / sum(samples), max(memory_used_bytes_max),
	avg(memory_capacity_bytes), avg(storage_used_bytes), avg(storage_capacity_bytes)
FROM console_machineusage
WHERE resolution = $2 AND sampled_at >= $3
GROUP BY 1, 3
ON CONFLICT (machine, resolution, sampled_at) DO UPDATE SET
	samples = excluded.samples,
	cpu_percent = excluded.cpu_percent, cpu_percent_max = excluded.cpu_percent_max,
	cpu_temp = excluded.cpu_temp, cpu_temp_max = excluded.cpu_temp_max,
	memory_used_bytes = excluded.memory_used_bytes, memory_used_bytes_max = excluded.memory_used_bytes_max,
	memory_capacity_bytes = excluded.memory_capacity_bytes,
	storage_used_bytes = excluded.storage_used_bytes, storage_capacity_bytes = excluded.storage_capacity_bytes`

// The newest minutes are left out because their traffic is still being collected
// (NETWORK_DELAY in console/usage_history.py).
const rollupDeploymentNetwork = `
INSERT INTO console_deploymentnetworkusage (
	namespace, deployment, resolution, sampled_at, samples,
	bytes_received, bytes_received_max, bytes_sent, bytes_sent_max
)
SELECT namespace, deployment, $1, date_trunc('hour', sampled_at, 'UTC'), sum(samples),
	sum(bytes_received::numeric * samples) / sum(samples), max(bytes_received_max),
	sum(bytes_sent::numeric * samples) / sum(samples), max(bytes_sent_max)
FROM console_deploymentnetworkusage
WHERE resolution = $2 AND sampled_at >= $3 AND sampled_at < now() - interval '190 seconds'
GROUP BY 1, 2, 4
ON CONFLICT (namespace, deployment, resolution, sampled_at) DO UPDATE SET
	samples = excluded.samples,
	bytes_received = excluded.bytes_received, bytes_received_max = excluded.bytes_received_max,
	bytes_sent = excluded.bytes_sent, bytes_sent_max = excluded.bytes_sent_max`

// rollupUsage recomputes the hourly rows from the minute rows, from the hour since is in.
// Only whole hours of minute rows are ever deleted (pruneUsage), so an hour that still has
// minute rows has all of them.
func rollupUsage(ctx context.Context, since, networkSince time.Time) error {
	return inUsageTx(ctx, func(ctx context.Context, tx pgx.Tx) error {
		for query, from := range map[string]time.Time{
			rollupDeploymentUsage: since, rollupMachineUsage: since, rollupDeploymentNetwork: networkSince,
		} {
			if _, err := tx.Exec(ctx, query, hourResolution, minuteResolution, from.UTC().Truncate(time.Hour)); err != nil {
				return err
			}
		}
		return nil
	})
}

func pruneUsage(ctx context.Context, now time.Time) error {
	return inUsageTx(ctx, func(ctx context.Context, tx pgx.Tx) error {
		for _, table := range []string{"console_deploymentusage", "console_machineusage", "console_deploymentnetworkusage"} {
			for resolution, before := range map[int]time.Time{
				minuteResolution: now.UTC().Add(-minuteRetention).Truncate(time.Hour), // whole hours, for rollupUsage
				hourResolution:   now.Add(-hourRetention),
			} {
				_, err := tx.Exec(ctx, "DELETE FROM "+table+" WHERE resolution = $1 AND sampled_at < $2", resolution, before)
				if err != nil {
					return fmt.Errorf("%s: %w", table, err)
				}
			}
		}
		return nil
	})
}
