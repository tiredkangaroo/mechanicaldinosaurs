package main

import "time"

// SchemaVersion is the version of the automation JSON this engine reads and writes.
// The console migrates older automations (one trigger, one condition, one action) to it.
const SchemaVersion = 2

// maxRuns is how many runs an automation keeps in its history.
const maxRuns = 50

// AutomationData is everything about an automation that is stored in the database
// (console_automation.json_data) and sent to and from the console.
//
// An automation reads: when <trigger> happens, if <conditions> hold, do <actions> in order.
type AutomationData struct {
	ID          string `json:"id"`
	Version     int    `json:"version"`
	Name        string `json:"name"`
	Description string `json:"description,omitempty"`
	Enabled     bool   `json:"enabled"`

	Trigger    Trigger    `json:"trigger"`
	Conditions Conditions `json:"conditions"`
	Actions    []Action   `json:"actions"`

	// CooldownSeconds is the least time between two runs started by the trigger.
	// Runs started by hand ignore it.
	CooldownSeconds float64 `json:"cooldown_seconds"`

	LastTriggered *time.Time `json:"last_triggered,omitempty"` // last time the trigger fired
	LastRun       *time.Time `json:"last_run,omitempty"`       // last time actions started running (not dry runs)
	LastSkip      string     `json:"last_skip,omitempty"`      // why the last trigger did not run the actions
	Runs          []Run      `json:"runs"`                     // newest first
}

// Trigger types.
const (
	TriggerScheduleOnce     = "schedule.once"
	TriggerScheduleInterval = "schedule.interval"
	TriggerScheduleCron     = "schedule.cron"

	TriggerDeploymentStatus    = "deployment.status"    // status changed (from/to filters)
	TriggerDeploymentMetric    = "deployment.metric"    // a usage metric crossed a threshold
	TriggerDeploymentHealth    = "deployment.health"    // health check became failing/healthy
	TriggerDeploymentPods      = "deployment.pods"      // a pod restarted, was OOM-killed or is crash-looping
	TriggerDeploymentRollout   = "deployment.rollout"   // rollout started, completed or failed
	TriggerDeploymentLifecycle = "deployment.lifecycle" // deployment created or deleted

	TriggerMachineConnectivity = "machine.connectivity" // machine went offline/came online
	TriggerMachineMetric       = "machine.metric"       // a machine metric crossed a threshold
	TriggerMachineRebooted     = "machine.rebooted"     // uptime went down

	TriggerVMStatus = "vm.status" // VM status changed

	TriggerWebhook            = "webhook"             // the automation's webhook URL was called
	TriggerManual             = "manual"              // only runs from the Run now button / API
	TriggerAutomationFinished = "automation.finished" // another automation finished a run
)

// Trigger says when an automation runs. Which fields are used depends on Type; target
// fields left empty match any deployment, machine or VM.
type Trigger struct {
	Type string `json:"type"`

	At       int64   `json:"at,omitempty"`       // schedule.once: Unix seconds
	Every    float64 `json:"every,omitempty"`    // schedule.interval: seconds
	Cron     string  `json:"cron,omitempty"`     // schedule.cron: 5-field cron expression
	Timezone string  `json:"timezone,omitempty"` // schedule.cron: IANA name, default UTC

	Namespace  string `json:"namespace,omitempty"`
	Deployment string `json:"deployment,omitempty"`
	Machine    string `json:"machine,omitempty"`
	VM         string `json:"vm,omitempty"`

	From  []string `json:"from,omitempty"`  // status triggers: previous status, empty = any
	To    []string `json:"to,omitempty"`    // status triggers: new status, empty = any
	Event string   `json:"event,omitempty"` // which event (pods, rollout, lifecycle) or state (health, connectivity)

	Metric     string  `json:"metric,omitempty"`
	Op         string  `json:"op,omitempty"` // "above" or "below"
	Threshold  float64 `json:"threshold"`
	ForSeconds float64 `json:"for_seconds,omitempty"` // the state must hold this long before firing
	Repeat     bool    `json:"repeat,omitempty"`      // metric triggers: keep firing (subject to cooldown) while crossed

	AutomationID string `json:"automation_id,omitempty"` // automation.finished
	Outcome      string `json:"outcome,omitempty"`       // automation.finished: succeeded, failed or empty for any

	// webhook: SHA-256 hex of the secret part of the URL (checked by the console, which
	// never stores the token itself). Token is the old plaintext form, hashed on load.
	TokenHash string `json:"token_hash,omitempty"`
	Token     string `json:"token,omitempty"`
}

// Conditions are checked against live state when the trigger fires.
type Conditions struct {
	Match string      `json:"match"` // "all" (default) or "any"
	Items []Condition `json:"items"`
}

// Condition is a comparison ("compare") or a time window ("time_window").
type Condition struct {
	Type     string   `json:"type"`
	Variable string   `json:"variable,omitempty"` // compare: dotted path, e.g. deployments.default.web.ready_replicas
	Op       Operator `json:"op,omitempty"`
	Value    any      `json:"value"`
	Not      bool     `json:"not,omitempty"`

	From     string `json:"from,omitempty"`     // time_window: "HH:MM"
	To       string `json:"to,omitempty"`       // time_window: "HH:MM" (may be before From to wrap midnight)
	Weekdays []int  `json:"weekdays,omitempty"` // time_window: 1 = Monday … 7 = Sunday, empty = every day
	Timezone string `json:"timezone,omitempty"` // time_window: IANA name, default UTC
}

// Action is one step of an automation. Which fields are used depends on Type; deployment,
// machine and VM targets left empty mean "the one that fired the trigger".
type Action struct {
	Type string `json:"type"`

	To             string `json:"to,omitempty"`              // email
	Subject        string `json:"subject,omitempty"`         // email
	Body           string `json:"body,omitempty"`            // email, webhook
	ConversationID string `json:"conversation_id,omitempty"` // slack
	Message        string `json:"message,omitempty"`         // slack
	URL            string `json:"url,omitempty"`             // webhook
	Method         string `json:"method,omitempty"`          // webhook, default POST

	Namespace  string `json:"namespace,omitempty"`
	Deployment string `json:"deployment,omitempty"`
	Machine    string `json:"machine,omitempty"`
	VM         string `json:"vm,omitempty"`

	Mode   string `json:"mode,omitempty"`   // deployment.scale: set, increase or decrease
	Amount int    `json:"amount,omitempty"` // deployment.scale
	Min    *int   `json:"min,omitempty"`    // deployment.scale: lower bound
	Max    *int   `json:"max,omitempty"`    // deployment.scale: upper bound

	Resources []ResourceChange `json:"resources,omitempty"` // deployment.resources

	Name  string `json:"name,omitempty"`  // deployment.set_env
	Value string `json:"value,omitempty"` // deployment.set_env

	Operation string `json:"operation,omitempty"` // vm.power: start, stop, restart; automation.toggle: enable, disable
	Force     bool   `json:"force,omitempty"`     // vm.power

	Seconds float64 `json:"seconds,omitempty"` // wait

	AutomationID string `json:"automation_id,omitempty"` // automation.toggle
}

// ResourceChange changes one CPU or memory request or limit.
type ResourceChange struct {
	Resource string `json:"resource"`      // cpu or memory
	Kind     string `json:"kind"`          // requests or limits
	Mode     string `json:"mode"`          // set or multiply
	Value    string `json:"value"`         // a quantity (set) or a factor (multiply)
	Max      string `json:"max,omitempty"` // multiply: never go above this quantity
}

// Action types run by the engine itself; every other type is run by the console.
const (
	ActionEmail            = "email"
	ActionSlack            = "slack"
	ActionWebhook          = "webhook"
	ActionWait             = "wait"
	ActionAutomationToggle = "automation.toggle"
)

// Run outcomes.
const (
	OutcomeRunning   = "running"
	OutcomeSucceeded = "succeeded"
	OutcomeFailed    = "failed"
	OutcomeSkipped   = "skipped" // a step that did not run because an earlier one failed
)

// Run is one execution of an automation's actions.
type Run struct {
	ID         string         `json:"id"`
	StartedAt  time.Time      `json:"started_at"`
	FinishedAt *time.Time     `json:"finished_at,omitempty"`
	Cause      string         `json:"cause"` // human-readable: what started the run
	Event      map[string]any `json:"event,omitempty"`
	Manual     bool           `json:"manual,omitempty"`
	DryRun     bool           `json:"dry_run,omitempty"`
	Outcome    string         `json:"outcome"`
	Conditions string         `json:"conditions,omitempty"` // dry runs: whether the conditions hold now
	Steps      []Step         `json:"steps"`
}

// Step is what happened to one action in a run.
type Step struct {
	Type    string `json:"type"`
	Outcome string `json:"outcome"`
	Message string `json:"message"`
}
