package main

import (
	"context"
	"log/slog"
	"sort"
	"sync"
	"time"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

// Event is something the watchers saw. Discrete events (a status change, a restart) have
// Kind set to the trigger type they match; snapshot events carry the whole current state
// so threshold triggers (metrics, health, connectivity) can check how long a state has held.
type Event struct {
	Kind        string
	Data        map[string]any
	Deployments map[string]DeploymentState
	Machines    map[string]MachineState
}

const (
	KindDeploymentsSnapshot = "deployments.snapshot"
	KindMachinesSnapshot    = "machines.snapshot"
)

var (
	deploymentPollInterval = 20 * time.Second
	machinePollInterval    = 30 * time.Second
)

// watch polls deployments (through the console) and machines and VMs (through their
// daemons) until ctx is done, dispatching what changed to the automations.
func watch(ctx context.Context) {
	go loop(ctx, deploymentPollInterval, func() func() {
		var previous map[string]DeploymentState
		return func() {
			current, err := fetchDeployments()
			if err != nil {
				slog.Warn("could not read deployments from the console", "error", err)
				return
			}
			currentState.setDeployments(current)
			usage.addDeployments(time.Now(), current)
			for _, ev := range diffDeployments(previous, current) {
				dispatch(ev)
			}
			dispatch(Event{Kind: KindDeploymentsSnapshot, Deployments: current})
			previous = current
		}
	}())

	go loop(ctx, machinePollInterval, func() func() {
		var previousMachines map[string]MachineState
		var previousVMs map[string]VMState
		return func() {
			machines, vms, err := fetchMachines()
			if err != nil {
				slog.Warn("could not read machines", "error", err)
				return
			}
			currentState.setMachines(machines, vms)
			usage.addMachines(time.Now(), machines)
			for _, ev := range diffMachines(previousMachines, machines, previousVMs, vms) {
				dispatch(ev)
			}
			dispatch(Event{Kind: KindMachinesSnapshot, Machines: machines})
			previousMachines, previousVMs = machines, vms
		}
	}())
}

func loop(ctx context.Context, every time.Duration, tick func()) {
	tick()
	ticker := time.NewTicker(every)
	defer ticker.Stop()
	for {
		select {
		case <-ticker.C:
			tick()
		case <-ctx.Done():
			return
		}
	}
}

func deploymentEvent(kind string, d DeploymentState, extra map[string]any) Event {
	data := d.Map()
	for k, v := range extra {
		data[k] = v
	}
	data["kind"] = kind
	return Event{Kind: kind, Data: data}
}

// diffDeployments turns two snapshots into discrete events. The first snapshot (previous
// is nil) produces none, so restarting the engine does not replay old changes.
func diffDeployments(previous, current map[string]DeploymentState) []Event {
	if previous == nil {
		return nil
	}
	var events []Event
	for _, key := range sortedKeys(current) {
		cur := current[key]
		prev, existed := previous[key]
		if !existed {
			events = append(events, deploymentEvent(TriggerDeploymentLifecycle, cur, map[string]any{"event": "created"}))
			continue
		}
		if prev.Status != cur.Status {
			events = append(events, deploymentEvent(TriggerDeploymentStatus, cur, map[string]any{"from": prev.Status, "to": cur.Status}))
		}
		if cur.Restarts > prev.Restarts {
			extra := map[string]any{"event": "restarted", "new_restarts": cur.Restarts - prev.Restarts, "reason": cur.LastTerminationReason}
			events = append(events, deploymentEvent(TriggerDeploymentPods, cur, extra))
			if cur.LastTerminationReason == "OOMKilled" {
				events = append(events, deploymentEvent(TriggerDeploymentPods, cur, map[string]any{"event": "oom_killed", "reason": "OOMKilled"}))
			}
		}
		if cur.CrashLooping && !prev.CrashLooping {
			events = append(events, deploymentEvent(TriggerDeploymentPods, cur, map[string]any{"event": "crash_loop", "reason": "CrashLoopBackOff"}))
		}
		if cur.Image != prev.Image {
			events = append(events, deploymentEvent(TriggerDeploymentRollout, cur, map[string]any{"event": "started", "previous_image": prev.Image}))
		}
		if cur.Rollout != prev.Rollout && (cur.Rollout == "complete" || cur.Rollout == "failed") {
			event := map[string]string{"complete": "completed", "failed": "failed"}[cur.Rollout]
			events = append(events, deploymentEvent(TriggerDeploymentRollout, cur, map[string]any{"event": event}))
		}
	}
	for _, key := range sortedKeys(previous) {
		if _, still := current[key]; !still {
			events = append(events, deploymentEvent(TriggerDeploymentLifecycle, previous[key], map[string]any{"event": "deleted"}))
		}
	}
	return events
}

// diffMachines finds reboots and VM status changes.
func diffMachines(previous, current map[string]MachineState, previousVMs, currentVMs map[string]VMState) []Event {
	if previous == nil {
		return nil
	}
	var events []Event
	for _, name := range sortedKeys(current) {
		cur, prev := current[name], previous[name]
		if !cur.Online || !prev.Online {
			continue
		}
		before, ok1 := prev.Metric("uptime")
		after, ok2 := cur.Metric("uptime")
		if ok1 && ok2 && after < before {
			data := cur.Map()
			data["kind"] = TriggerMachineRebooted
			data["previous_uptime"] = before
			events = append(events, Event{Kind: TriggerMachineRebooted, Data: data})
		}
	}
	for _, key := range sortedKeys(currentVMs) {
		cur := currentVMs[key]
		prev, existed := previousVMs[key]
		if !existed || prev.Status == cur.Status {
			continue
		}
		data := toMap(cur)
		data["kind"] = TriggerVMStatus
		data["from"], data["to"] = prev.Status, cur.Status
		events = append(events, Event{Kind: TriggerVMStatus, Data: data})
	}
	return events
}

func sortedKeys[V any](m map[string]V) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

// fetchMachines asks every registered machine's daemon for its info and VMs, in parallel.
func fetchMachines() (map[string]MachineState, map[string]VMState, error) {
	machines, err := getMachines()
	if err != nil {
		return nil, nil, err
	}
	var mu sync.Mutex
	var wg sync.WaitGroup
	states := map[string]MachineState{}
	vms := map[string]VMState{}
	for _, m := range machines {
		wg.Add(1)
		go func(m Machine) {
			defer wg.Done()
			state := MachineState{Name: m.Name, Info: map[string]any{}}
			info, err := server.Call(server.GetInfoRequest, m.Hostport, struct{}{}, m.Secret)
			var machineVMs []server.VM
			if err != nil {
				state.Error = err.Error()
			} else {
				state.Online = true
				state.Info = info.Map()
				if info.MemoryCapacity > 0 {
					state.Info["memory_percent"] = 100 * float64(info.MemoryUsed) / float64(info.MemoryCapacity)
				}
				if info.StorageCapacity > 0 {
					state.Info["storage_percent"] = 100 * float64(info.StorageUsed) / float64(info.StorageCapacity)
				}
				// not every machine can run VMs; a failure here just means no VMs
				if list, err := server.Call(server.ListVMsRequest, m.Hostport, struct{}{}, m.Secret); err == nil {
					machineVMs = *list
				}
			}
			mu.Lock()
			defer mu.Unlock()
			states[m.Name] = state
			for _, vm := range machineVMs {
				v := VMState{Machine: m.Name, VM: vm.Config.Name, Status: vm.Status, MemoryUsedMiB: vm.MemoryUsedMiB, DiskUsedGiB: vm.DiskUsedGiB}
				vms[v.Key()] = v
			}
		}(m)
	}
	wg.Wait()
	return states, vms, nil
}

type Machine struct {
	Name     string
	Hostport string
	Secret   string
}

var getMachines = func() ([]Machine, error) {
	rows, err := pool.Query(context.Background(), "SELECT name, hostport, secret_key FROM console_machine")
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var ms []Machine
	for rows.Next() {
		var m Machine
		if err := rows.Scan(&m.Name, &m.Hostport, &m.Secret); err != nil {
			slog.Error("failed to scan machine", "error", err)
			continue
		}
		ms = append(ms, m)
	}
	return ms, rows.Err()
}
