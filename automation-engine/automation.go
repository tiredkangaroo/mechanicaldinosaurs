package main

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"log/slog"
	"sort"
	"strings"
	"sync"
	"time"
)

// Automation is a loaded automation: its stored data plus what the engine needs at run time.
type Automation struct {
	mu     sync.Mutex
	d      AutomationData
	cancel chan struct{}          // closed when the automation is disabled; stops schedules and waits
	levels map[string]*levelState // threshold triggers: per-target state, keyed by target

	// deleted is set by Delete (with mu and saveMu held). A deleted automation is never
	// saved, enabled or run again, so a run that was in flight cannot re-create its row.
	deleted bool
	queued  int // triggered runs waiting for runMu, at most maxQueuedRuns

	runMu  sync.Mutex // one triggered run at a time
	saveMu sync.Mutex // keeps saves in order
}

// levelState tracks one target (a deployment or machine) for a threshold trigger.
type levelState struct {
	armed  bool      // the state has been seen not holding (for "becomes" triggers)
	active bool      // the state holds now
	since  time.Time // when it started holding
	fired  bool      // the trigger fired during this stretch
}

func newAutomation(d AutomationData) *Automation {
	d.Version = SchemaVersion
	d.Trigger = hashWebhookToken(d.Trigger)
	if d.Runs == nil {
		d.Runs = []Run{}
	}
	return &Automation{d: d, levels: map[string]*levelState{}}
}

// hashWebhookToken replaces a plaintext webhook token (stored before tokens were
// hashed) with its SHA-256 hash, so it is never written back in plaintext.
func hashWebhookToken(t Trigger) Trigger {
	if t.Token != "" {
		if t.TokenHash == "" {
			sum := sha256.Sum256([]byte(t.Token))
			t.TokenHash = hex.EncodeToString(sum[:])
		}
		t.Token = ""
	}
	return t
}

// data returns a copy that is safe to read and marshal without the lock.
func (a *Automation) data() AutomationData {
	a.mu.Lock()
	defer a.mu.Unlock()
	d := a.d
	d.Runs = append([]Run(nil), a.d.Runs...)
	d.Actions = append([]Action(nil), a.d.Actions...)
	return d
}

// save writes the automation to the database, unless it has been deleted.
func (a *Automation) save() {
	a.saveMu.Lock()
	defer a.saveMu.Unlock()
	a.mu.Lock()
	deleted := a.deleted
	a.mu.Unlock()
	if deleted {
		return // Delete holds saveMu, so this cannot race with removing the row
	}
	saveAutomation(a.data())
}

// Delete stops the automation and removes its row. Runs that are waiting are dropped and
// later saves do nothing, so the automation does not come back.
func (a *Automation) Delete() {
	a.saveMu.Lock()
	defer a.saveMu.Unlock()
	a.mu.Lock()
	a.deleted = true
	a.disableLocked()
	id := a.d.ID
	a.mu.Unlock()
	deleteAutomationRow(id)
}

func (a *Automation) Enable() error {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.deleted {
		return fmt.Errorf("the automation was deleted")
	}
	if a.d.Enabled {
		return nil
	}
	cancel := make(chan struct{})
	if err := a.startSchedule(cancel); err != nil {
		return err
	}
	a.cancel = cancel
	a.levels = map[string]*levelState{}
	a.d.Enabled = true
	return nil
}

func (a *Automation) Disable() error {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.disableLocked()
	return nil
}

func (a *Automation) disableLocked() {
	if a.cancel != nil {
		close(a.cancel)
		a.cancel = nil
	}
	a.d.Enabled = false
}

// Update replaces the definition, keeping history. An enabled automation is restarted
// with the new trigger; if that fails it is left disabled and the error returned.
func (a *Automation) Update(def AutomationData) error {
	a.mu.Lock()
	wasEnabled := a.d.Enabled
	a.disableLocked()
	a.d.Name = def.Name
	a.d.Description = def.Description
	a.d.Trigger = hashWebhookToken(def.Trigger)
	a.d.Conditions = def.Conditions
	a.d.Actions = def.Actions
	a.d.CooldownSeconds = def.CooldownSeconds
	a.d.LastSkip = ""
	a.mu.Unlock()
	if wasEnabled {
		return a.Enable()
	}
	return nil
}

func (a *Automation) ClearRuns() {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.d.Runs = []Run{}
	a.d.LastSkip = ""
}

// startSchedule starts the timer goroutine for schedule triggers. Called with a.mu held.
func (a *Automation) startSchedule(cancel chan struct{}) error {
	t := a.d.Trigger
	switch t.Type {
	case TriggerScheduleOnce:
		at := time.Unix(t.At, 0)
		if !at.After(time.Now()) {
			return fmt.Errorf("the scheduled time %s has passed", at.UTC().Format(time.RFC1123))
		}
		go func() {
			timer := time.NewTimer(time.Until(at))
			defer timer.Stop()
			select {
			case <-timer.C:
				// run here rather than in the background, so the automation is still
				// enabled while it runs and its waits stop only if someone disables it
				cause := "Scheduled time " + at.UTC().Format(time.RFC1123)
				if gen, ok := a.enqueue(cause); ok {
					a.runTriggered(cause, map[string]any{"kind": t.Type, "time": t.At}, gen)
				}
				// a one-off schedule has nothing left to do
				a.mu.Lock()
				if a.cancel == cancel {
					a.disableLocked()
				}
				a.mu.Unlock()
				a.save()
			case <-cancel:
			}
		}()
	case TriggerScheduleInterval:
		if t.Every < 1 {
			return fmt.Errorf("the interval must be at least one second")
		}
		every := time.Duration(t.Every * float64(time.Second))
		go func() {
			ticker := time.NewTicker(every)
			defer ticker.Stop()
			for count := 1; ; count++ {
				select {
				case <-ticker.C:
					a.trigger("Every "+every.String(), map[string]any{"kind": t.Type, "interval": t.Every, "count": count})
				case <-cancel:
					return
				}
			}
		}()
	case TriggerScheduleCron:
		schedule, err := ParseCron(t.Cron)
		if err != nil {
			return err
		}
		loc, err := loadLocation(t.Timezone)
		if err != nil {
			return err
		}
		go func() {
			for {
				next := schedule.Next(time.Now().In(loc))
				if next.IsZero() {
					return
				}
				timer := time.NewTimer(time.Until(next))
				select {
				case <-timer.C:
					a.trigger("Schedule "+t.Cron, map[string]any{"kind": t.Type, "cron": t.Cron, "time": next.Unix()})
				case <-cancel:
					timer.Stop()
					return
				}
			}
		}()
	}
	return nil
}

// observe returns the event data for every time ev fires this automation's trigger.
func (a *Automation) observe(ev Event, now time.Time) []map[string]any {
	a.mu.Lock()
	defer a.mu.Unlock()
	if !a.d.Enabled {
		return nil
	}
	t := a.d.Trigger
	data := ev.Data
	match := func(want string, key string) bool { return want == "" || want == fmt.Sprint(data[key]) }

	switch t.Type {
	case TriggerDeploymentStatus:
		if ev.Kind == t.Type && match(t.Namespace, "namespace") && match(t.Deployment, "deployment") &&
			inList(t.From, data["from"]) && inList(t.To, data["to"]) {
			return []map[string]any{data}
		}
	case TriggerDeploymentPods, TriggerDeploymentRollout, TriggerDeploymentLifecycle:
		if ev.Kind == t.Type && match(t.Namespace, "namespace") && match(t.Deployment, "deployment") && match(t.Event, "event") {
			return []map[string]any{data}
		}
	case TriggerMachineRebooted:
		if ev.Kind == t.Type && match(t.Machine, "machine") {
			return []map[string]any{data}
		}
	case TriggerVMStatus:
		if ev.Kind == t.Type && match(t.Machine, "machine") && match(t.VM, "vm") &&
			inList(t.From, data["from"]) && inList(t.To, data["to"]) {
			return []map[string]any{data}
		}
	case TriggerAutomationFinished:
		if ev.Kind == t.Type && data["automation_id"] != a.d.ID && match(t.AutomationID, "automation_id") && match(t.Outcome, "outcome") {
			return []map[string]any{data}
		}

	case TriggerDeploymentMetric, TriggerDeploymentHealth:
		if ev.Kind != KindDeploymentsSnapshot {
			return nil
		}
		var fired []map[string]any
		for _, key := range sortedKeys(ev.Deployments) {
			d := ev.Deployments[key]
			if (t.Namespace != "" && t.Namespace != d.Namespace) || (t.Deployment != "" && t.Deployment != d.Deployment) {
				continue
			}
			out := d.Map()
			var holds, needsArming bool
			if t.Type == TriggerDeploymentMetric {
				v := d.Metrics[t.Metric]
				if v == nil {
					continue // unknown right now: keep the current state
				}
				holds = crosses(t, *v)
				out["metric"], out["value"], out["threshold"] = t.Metric, *v, t.Threshold
			} else {
				if d.HealthCheck == nil {
					continue
				}
				holds, needsArming = *d.HealthCheck == t.Event, true
			}
			out["kind"] = t.Type
			if a.level(key, holds, needsArming, now) {
				fired = append(fired, out)
			}
		}
		return fired

	case TriggerMachineMetric, TriggerMachineConnectivity:
		if ev.Kind != KindMachinesSnapshot {
			return nil
		}
		var fired []map[string]any
		for _, name := range sortedKeys(ev.Machines) {
			m := ev.Machines[name]
			if t.Machine != "" && t.Machine != name {
				continue
			}
			out := m.Map()
			var holds, needsArming bool
			if t.Type == TriggerMachineMetric {
				v, ok := m.Metric(t.Metric)
				if !m.Online || !ok {
					continue
				}
				holds = crosses(t, v)
				out["metric"], out["value"], out["threshold"] = t.Metric, v, t.Threshold
			} else {
				holds, needsArming = m.Online == (t.Event == "online"), true
				if m.Error != "" {
					out["error"] = m.Error
				}
			}
			out["kind"] = t.Type
			if a.level(name, holds, needsArming, now) {
				fired = append(fired, out)
			}
		}
		return fired
	}
	return nil
}

func crosses(t Trigger, v float64) bool {
	if t.Op == "below" {
		return v < t.Threshold
	}
	return v > t.Threshold
}

// level updates a threshold trigger's state for one target and reports whether to fire.
// It fires once the state has held for ForSeconds, then again only after the state stops
// holding, unless Repeat is set. "Becomes" triggers (health, connectivity) must first see
// the state not holding, so a machine that is already offline when the engine starts
// does not count as going offline.
func (a *Automation) level(key string, holds, needsArming bool, now time.Time) bool {
	st, ok := a.levels[key]
	if !ok {
		st = &levelState{armed: !needsArming}
		a.levels[key] = st
	}
	if !holds {
		*st = levelState{armed: true}
		return false
	}
	if !st.armed {
		return false
	}
	if !st.active {
		st.active, st.since = true, now
	}
	if now.Sub(st.since) < time.Duration(a.d.Trigger.ForSeconds*float64(time.Second)) {
		return false
	}
	if st.fired && !a.d.Trigger.Repeat {
		return false
	}
	st.fired = true
	return true
}

func inList(list []string, v any) bool {
	if len(list) == 0 {
		return true
	}
	s := fmt.Sprint(v)
	for _, item := range list {
		if strings.EqualFold(item, s) {
			return true
		}
	}
	return false
}

// maxQueuedRuns is how many triggered runs may wait while another run is in progress.
// Triggers that fire beyond that are skipped instead of piling up goroutines.
const maxQueuedRuns = 5

// trigger runs the automation because its trigger fired. The run waits for any run in
// progress and is dropped if the automation is disabled, changed or deleted meanwhile.
func (a *Automation) trigger(cause string, event map[string]any) {
	if gen, ok := a.enqueue(cause); ok {
		go a.runTriggered(cause, event, gen)
	}
}

// enqueue reserves a place for a triggered run and returns the enabled generation it
// belongs to (the cancel channel of the current Enable). It says no if the automation
// is disabled or deleted, or too many runs are already waiting.
func (a *Automation) enqueue(cause string) (chan struct{}, bool) {
	a.mu.Lock()
	if a.deleted || a.cancel == nil {
		a.mu.Unlock()
		return nil, false
	}
	if a.queued >= maxQueuedRuns {
		a.d.LastSkip = cause + ": skipped, too many runs already waiting"
		id := a.d.ID
		a.mu.Unlock()
		slog.Info("automation skipped", "automation_id", id, "reason", "too many runs waiting")
		a.save()
		return nil, false
	}
	a.queued++
	gen := a.cancel
	a.mu.Unlock()
	return gen, true
}

// runTriggered runs a run reserved by enqueue once no other run is in progress, unless
// the automation was disabled, changed or deleted while it waited.
func (a *Automation) runTriggered(cause string, event map[string]any, gen chan struct{}) {
	a.runMu.Lock()
	defer a.runMu.Unlock()
	a.mu.Lock()
	a.queued--
	stale := a.staleLocked(gen)
	id := a.d.ID
	a.mu.Unlock()
	if stale {
		slog.Info("automation run dropped: disabled, changed or deleted while it waited", "automation_id", id, "cause", cause)
		return
	}
	a.executeLocked(cause, event, false, false, gen)
}

// staleLocked says whether a run must stop: the automation was deleted, or (for runs
// started by a trigger) disabled or changed since. Called with a.mu held.
func (a *Automation) staleLocked(gen chan struct{}) bool {
	return a.deleted || (gen != nil && a.cancel != gen)
}

func (a *Automation) stale(gen chan struct{}) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.staleLocked(gen)
}

// execute checks conditions and cooldown (unless manual) and runs the actions. Dry runs
// describe each action instead of doing it and are kept in the history like other runs.
func (a *Automation) execute(cause string, event map[string]any, manual, dryRun bool) Run {
	if !dryRun {
		a.runMu.Lock()
		defer a.runMu.Unlock()
	}
	return a.executeLocked(cause, event, manual, dryRun, nil)
}

// executeLocked is execute with runMu held (unless dryRun). gen is the enabled generation
// of a triggered run, or nil for runs that are not tied to one (by hand, dry runs).
func (a *Automation) executeLocked(cause string, event map[string]any, manual, dryRun bool, gen chan struct{}) Run {
	now := time.Now().UTC() // stored times are UTC
	d := a.data()
	ctx := newContext(&d, event, now)
	ok, condErr := d.Conditions.Evaluate(ctx, now)

	a.mu.Lock()
	if a.staleLocked(gen) {
		a.mu.Unlock()
		return Run{Outcome: OutcomeSkipped, Cause: cause + ": skipped, the automation was disabled, changed or deleted"}
	}
	cancel := a.cancel
	if gen != nil {
		cancel = gen
	}
	if !manual && !dryRun {
		a.d.LastTriggered = &now
		skip := ""
		if cooldown := time.Duration(d.CooldownSeconds * float64(time.Second)); d.LastRun != nil && now.Sub(*d.LastRun) < cooldown {
			skip = fmt.Sprintf("%s: skipped, cooling down until %s", cause, d.LastRun.Add(cooldown).UTC().Format(time.RFC1123))
		} else if condErr == nil && !ok {
			skip = cause + ": skipped, conditions not met"
		}
		if skip != "" {
			a.d.LastSkip = skip
			a.mu.Unlock()
			slog.Info("automation skipped", "automation_id", d.ID, "reason", skip)
			a.save()
			return Run{Outcome: OutcomeSkipped, Cause: skip}
		}
		a.d.LastSkip = ""
	}
	run := Run{ID: newID(), StartedAt: now, Cause: cause, Event: event, Manual: manual, DryRun: dryRun, Outcome: OutcomeRunning, Steps: []Step{}}
	if dryRun {
		switch {
		case condErr != nil:
			run.Conditions = "could not be checked: " + condErr.Error()
		case ok:
			run.Conditions = "met"
		default:
			run.Conditions = "not met"
		}
	} else {
		a.d.LastRun = &now
	}
	a.d.Runs = append([]Run{run}, a.d.Runs...)
	if len(a.d.Runs) > maxRuns {
		a.d.Runs = a.d.Runs[:maxRuns]
	}
	a.mu.Unlock()
	a.save()
	slog.Info("automation running", "automation_id", d.ID, "cause", cause, "dry_run", dryRun)

	failed := false
	if condErr != nil && !manual && !dryRun {
		failed = true
		run.Steps = append(run.Steps, Step{Type: "conditions", Outcome: OutcomeFailed, Message: condErr.Error()})
	}
	for _, action := range d.Actions {
		if failed && !dryRun {
			run.Steps = append(run.Steps, Step{Type: action.Type, Outcome: OutcomeSkipped, Message: "Not run because an earlier step failed"})
			continue
		}
		if !dryRun && a.stale(gen) {
			failed = true
			run.Steps = append(run.Steps, Step{Type: action.Type, Outcome: OutcomeSkipped, Message: "Not run because the automation was disabled, changed or deleted"})
			continue
		}
		message, err := runAction(&d, action, ctx, dryRun, manual, cancel)
		step := Step{Type: action.Type, Outcome: OutcomeSucceeded, Message: message}
		if err != nil {
			failed = true
			step.Outcome, step.Message = OutcomeFailed, err.Error()
			slog.Error("automation action failed", "automation_id", d.ID, "action", action.Type, "error", err)
		}
		run.Steps = append(run.Steps, step)
	}
	finished := time.Now().UTC()
	run.FinishedAt = &finished
	run.Outcome = OutcomeSucceeded
	if failed {
		run.Outcome = OutcomeFailed
	}

	a.mu.Lock()
	for i := range a.d.Runs {
		if a.d.Runs[i].ID == run.ID {
			a.d.Runs[i] = run
		}
	}
	a.mu.Unlock()
	a.save()

	if !dryRun && !a.stale(nil) {
		dispatch(Event{Kind: TriggerAutomationFinished, Data: map[string]any{
			"kind": TriggerAutomationFinished, "automation_id": d.ID, "automation_name": d.Name,
			"outcome": run.Outcome, "run_id": run.ID,
		}})
	}
	return run
}

// manualEvent is the event for runs started by hand: the trigger's own targets, so
// actions that act on "the deployment that fired the trigger" still have one.
func manualEvent(t Trigger, extra map[string]any) map[string]any {
	event := map[string]any{"kind": TriggerManual}
	for key, value := range map[string]string{"namespace": t.Namespace, "deployment": t.Deployment, "machine": t.Machine, "vm": t.VM} {
		if value != "" {
			event[key] = value
		}
	}
	for k, v := range extra {
		event[k] = v
	}
	return event
}

func newID() string {
	b := make([]byte, 8)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

// Registry holds every loaded automation.
type Registry struct {
	mu    sync.RWMutex
	items map[string]*Automation
}

var registry = &Registry{items: map[string]*Automation{}}

func (r *Registry) get(id string) *Automation {
	r.mu.RLock()
	defer r.mu.RUnlock()
	return r.items[id]
}

func (r *Registry) add(a *Automation) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.items[a.d.ID] = a
}

func (r *Registry) remove(id string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	delete(r.items, id)
}

func (r *Registry) list() []*Automation {
	r.mu.RLock()
	defer r.mu.RUnlock()
	out := make([]*Automation, 0, len(r.items))
	for _, a := range r.items {
		out = append(out, a)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].d.ID < out[j].d.ID })
	return out
}

// dispatch hands an event to every automation and starts the runs it fires.
func dispatch(ev Event) {
	now := time.Now()
	for _, a := range registry.list() {
		for _, data := range a.observe(ev, now) {
			a.trigger(describeCause(a.data().Trigger, data), data)
		}
	}
}

// describeCause says in words what fired a trigger, for the run history.
func describeCause(t Trigger, data map[string]any) string {
	target := fmt.Sprintf("%v/%v", data["namespace"], data["deployment"])
	switch t.Type {
	case TriggerDeploymentStatus:
		return fmt.Sprintf("%s changed from %v to %v", target, data["from"], data["to"])
	case TriggerDeploymentMetric:
		return fmt.Sprintf("%s %s was %s (%s %s)", target, t.Metric, formatValue(data["value"]), t.Op, formatValue(t.Threshold))
	case TriggerDeploymentHealth:
		return fmt.Sprintf("%s health check is %s", target, t.Event)
	case TriggerDeploymentPods:
		return fmt.Sprintf("%s pod event: %v", target, data["event"])
	case TriggerDeploymentRollout:
		return fmt.Sprintf("%s rollout %v (%v)", target, data["event"], data["image"])
	case TriggerDeploymentLifecycle:
		return fmt.Sprintf("%s was %v", target, data["event"])
	case TriggerMachineConnectivity:
		return fmt.Sprintf("Machine %v is %s", data["machine"], t.Event)
	case TriggerMachineMetric:
		return fmt.Sprintf("Machine %v %s was %s (%s %s)", data["machine"], t.Metric, formatValue(data["value"]), t.Op, formatValue(t.Threshold))
	case TriggerMachineRebooted:
		return fmt.Sprintf("Machine %v rebooted", data["machine"])
	case TriggerVMStatus:
		return fmt.Sprintf("VM %v on %v changed from %v to %v", data["vm"], data["machine"], data["from"], data["to"])
	case TriggerAutomationFinished:
		return fmt.Sprintf("Automation %q finished: %v", data["automation_name"], data["outcome"])
	}
	return t.Type
}
