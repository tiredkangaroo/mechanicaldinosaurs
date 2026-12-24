package main

import (
	"encoding/json"
	"sync"
)

// DeploymentState is one Kubernetes deployment as the console reports it
// (console/automation_state.py builds this).
type DeploymentState struct {
	Namespace             string              `json:"namespace"`
	Deployment            string              `json:"deployment"`
	Status                string              `json:"status"`
	Image                 string              `json:"image"`
	DesiredReplicas       int                 `json:"desired_replicas"`
	ReadyReplicas         int                 `json:"ready_replicas"`
	CurrentReplicas       int                 `json:"current_replicas"`
	UnavailableReplicas   int                 `json:"unavailable_replicas"`
	HealthCheck           *string             `json:"health_check"` // "healthy", "failing" or null when there is none
	Restarts              int                 `json:"restarts"`
	LastTerminationReason string              `json:"last_termination_reason"`
	CrashLooping          bool                `json:"crash_looping"`
	Rollout               string              `json:"rollout"` // progressing, complete or failed
	Metrics               map[string]*float64 `json:"metrics"` // null when unknown (no metrics server, no limit, …)
	Usage                 *DeploymentUsage    `json:"usage"`   // recorded for the usage charts (usage.go); null when unknown
}

func (d DeploymentState) Key() string { return d.Namespace + "/" + d.Deployment }

// Map is the deployment as conditions and templates see it: every field plus the
// metrics at the top level (deployments.<namespace>.<name>.cpu_percent_of_limit).
func (d DeploymentState) Map() map[string]any {
	m := toMap(d)
	delete(m, "metrics")
	delete(m, "usage")
	for k, v := range d.Metrics {
		if v == nil {
			m[k] = nil
		} else {
			m[k] = *v
		}
	}
	return m
}

// MachineState is one registered machine as seen by its daemon.
type MachineState struct {
	Name   string         `json:"machine"`
	Online bool           `json:"online"`
	Error  string         `json:"error,omitempty"`
	Info   map[string]any `json:"info"` // server.Info.Map() plus memory_percent and storage_percent
}

func (m MachineState) Map() map[string]any {
	out := map[string]any{"machine": m.Name, "online": m.Online}
	for k, v := range m.Info {
		out[k] = v
	}
	return out
}

func (m MachineState) Metric(name string) (float64, bool) {
	v, ok := m.Info[name]
	if !ok || v == nil {
		return 0, false
	}
	f, err := num(v)
	return f, err == nil
}

// VMState is one VM on a machine.
type VMState struct {
	Machine       string `json:"machine"`
	VM            string `json:"vm"`
	Status        string `json:"status"`
	MemoryUsedMiB uint   `json:"memory_used_mib"`
	DiskUsedGiB   uint   `json:"disk_used_gib"`
}

func (v VMState) Key() string { return v.Machine + "/" + v.VM }

// State is the most recent observation of everything, for conditions and templates.
type State struct {
	mu          sync.RWMutex
	deployments map[string]DeploymentState
	machines    map[string]MachineState
	vms         map[string]VMState
}

var currentState = &State{}

func (s *State) setDeployments(ds map[string]DeploymentState) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.deployments = ds
}

func (s *State) setMachines(ms map[string]MachineState, vms map[string]VMState) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.machines = ms
	s.vms = vms
}

// views returns deployments as namespace -> name -> fields, machines as name -> fields
// and VMs as machine -> name -> fields.
func (s *State) views() (map[string]any, map[string]any, map[string]any) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	deployments := map[string]any{}
	for _, d := range s.deployments {
		ns, ok := deployments[d.Namespace].(map[string]any)
		if !ok {
			ns = map[string]any{}
			deployments[d.Namespace] = ns
		}
		ns[d.Deployment] = d.Map()
	}
	machines := map[string]any{}
	for name, m := range s.machines {
		machines[name] = m.Map()
	}
	vms := map[string]any{}
	for _, v := range s.vms {
		byMachine, ok := vms[v.Machine].(map[string]any)
		if !ok {
			byMachine = map[string]any{}
			vms[v.Machine] = byMachine
		}
		byMachine[v.VM] = toMap(v)
	}
	return deployments, machines, vms
}

func toMap(v any) map[string]any {
	data, _ := json.Marshal(v)
	m := map[string]any{}
	_ = json.Unmarshal(data, &m)
	return m
}
