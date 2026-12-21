package main

import (
	"encoding/json"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"
)

func init() {
	saveAutomation = func(AutomationData) {}
	deleteAutomationRow = func(string) {}
}

func mustTime(t *testing.T, s string) time.Time {
	t.Helper()
	v, err := time.Parse("2006-01-02 15:04", s)
	if err != nil {
		t.Fatal(err)
	}
	return v
}

func TestCronNext(t *testing.T) {
	cases := []struct{ expr, from, want string }{
		{"0 22 * * *", "2026-12-16 21:59", "2026-12-16 22:00"},
		{"0 22 * * *", "2026-12-16 22:00", "2026-12-17 22:00"},
		{"*/15 * * * *", "2026-12-16 10:07", "2026-12-16 10:15"},
		{"0 9 * * 1-5", "2026-12-19 08:00", "2026-12-21 09:00"}, // Saturday -> Monday
		{"30 8 1 * *", "2026-12-16 00:00", "2027-01-01 08:30"},
		{"@hourly", "2026-12-16 10:30", "2026-12-16 11:00"},
		{"0 0 29 2 *", "2026-03-01 00:00", "2028-02-29 00:00"},
		{"0 12 * * 7", "2026-12-16 00:00", "2026-12-20 12:00"}, // 7 is Sunday too
	}
	for _, c := range cases {
		s, err := ParseCron(c.expr)
		if err != nil {
			t.Fatalf("%s: %v", c.expr, err)
		}
		got := s.Next(mustTime(t, c.from))
		if want := mustTime(t, c.want); !got.Equal(want) {
			t.Errorf("%s after %s = %s, want %s", c.expr, c.from, got, want)
		}
	}
	for _, bad := range []string{"", "* * * *", "60 * * * *", "* 24 * * *", "*/0 * * * *", "a * * * *"} {
		if _, err := ParseCron(bad); err == nil {
			t.Errorf("ParseCron(%q) should fail", bad)
		}
	}
}

func TestCronHalfHourZone(t *testing.T) {
	loc, err := time.LoadLocation("Asia/Kolkata")
	if err != nil {
		t.Skip("no tzdata")
	}
	s, _ := ParseCron("0 9 * * *")
	got := s.Next(time.Date(2026, 12, 16, 7, 45, 0, 0, loc))
	if want := time.Date(2026, 12, 16, 9, 0, 0, 0, loc); !got.Equal(want) {
		t.Fatalf("got %s, want %s", got, want)
	}
}

func f(v float64) *float64 { return &v }

func dep(ns, name, status string) DeploymentState {
	return DeploymentState{Namespace: ns, Deployment: name, Status: status, Image: "app:1", Rollout: "complete", Metrics: map[string]*float64{}}
}

func kinds(events []Event) []string {
	var out []string
	for _, e := range events {
		k := e.Kind
		if ev, ok := e.Data["event"]; ok {
			k += ":" + ev.(string)
		}
		out = append(out, k)
	}
	return out
}

func TestDiffDeployments(t *testing.T) {
	prev := map[string]DeploymentState{"default/web": dep("default", "web", "Healthy"), "default/old": dep("default", "old", "Healthy")}
	if got := diffDeployments(nil, prev); got != nil {
		t.Fatalf("first snapshot should produce no events, got %v", kinds(got))
	}
	web := dep("default", "web", "Critical")
	web.Restarts, web.LastTerminationReason, web.CrashLooping = 2, "OOMKilled", true
	web.Image, web.Rollout = "app:2", "progressing"
	cur := map[string]DeploymentState{"default/web": web, "default/new": dep("default", "new", "Healthy")}

	got := strings.Join(kinds(diffDeployments(prev, cur)), ",")
	want := "deployment.lifecycle:created,deployment.status,deployment.pods:restarted,deployment.pods:oom_killed,deployment.pods:crash_loop,deployment.rollout:started,deployment.lifecycle:deleted"
	if got != want {
		t.Fatalf("events\n got %s\nwant %s", got, want)
	}

	done := web
	done.Rollout = "complete"
	got = strings.Join(kinds(diffDeployments(map[string]DeploymentState{"default/web": web}, map[string]DeploymentState{"default/web": done})), ",")
	if got != "deployment.rollout:completed" {
		t.Fatalf("got %s", got)
	}
}

func TestDiffMachines(t *testing.T) {
	prev := map[string]MachineState{"a": {Name: "a", Online: true, Info: map[string]any{"uptime": uint64(5000)}}}
	cur := map[string]MachineState{"a": {Name: "a", Online: true, Info: map[string]any{"uptime": uint64(30)}}}
	prevVMs := map[string]VMState{"a/vm1": {Machine: "a", VM: "vm1", Status: "running"}}
	curVMs := map[string]VMState{"a/vm1": {Machine: "a", VM: "vm1", Status: "stopped"}}
	got := diffMachines(prev, cur, prevVMs, curVMs)
	if len(got) != 2 || got[0].Kind != TriggerMachineRebooted || got[1].Kind != TriggerVMStatus || got[1].Data["from"] != "running" {
		t.Fatalf("got %#v", got)
	}
}

func enabledAutomation(t *testing.T, trig Trigger) *Automation {
	t.Helper()
	a := newAutomation(AutomationData{ID: "a1", Name: "test", Trigger: trig})
	if err := a.Enable(); err != nil {
		t.Fatal(err)
	}
	return a
}

func TestMetricTriggerWaitsForDurationAndFiresOnce(t *testing.T) {
	a := enabledAutomation(t, Trigger{Type: TriggerDeploymentMetric, Namespace: "default", Deployment: "web", Metric: "cpu_percent_of_limit", Op: "above", Threshold: 80, ForSeconds: 60})
	snap := func(v float64) Event {
		d := dep("default", "web", "Healthy")
		d.Metrics["cpu_percent_of_limit"] = f(v)
		return Event{Kind: KindDeploymentsSnapshot, Deployments: map[string]DeploymentState{d.Key(): d}}
	}
	t0 := time.Now()
	steps := []struct {
		value float64
		at    time.Duration
		fires bool
	}{
		{90, 0, false},               // crossed, but not for long enough
		{95, 30 * time.Second, false},
		{91, 61 * time.Second, true}, // held for a minute
		{92, 90 * time.Second, false}, // already fired during this stretch
		{50, 100 * time.Second, false},
		{85, 110 * time.Second, false}, // a new stretch starts the clock again
		{85, 171 * time.Second, true},
	}
	for i, s := range steps {
		fired := a.observe(snap(s.value), t0.Add(s.at))
		if (len(fired) == 1) != s.fires {
			t.Fatalf("step %d: fired=%d, want %v", i, len(fired), s.fires)
		}
	}
	// unknown metrics do not reset the state
	d := dep("default", "web", "Healthy")
	if got := a.observe(Event{Kind: KindDeploymentsSnapshot, Deployments: map[string]DeploymentState{d.Key(): d}}, t0.Add(200*time.Second)); len(got) != 0 {
		t.Fatal("unknown metric fired")
	}
}

func TestMetricTriggerRepeat(t *testing.T) {
	a := enabledAutomation(t, Trigger{Type: TriggerMachineMetric, Machine: "m", Metric: "cpu_temp", Op: "above", Threshold: 70, Repeat: true})
	ev := Event{Kind: KindMachinesSnapshot, Machines: map[string]MachineState{"m": {Name: "m", Online: true, Info: map[string]any{"cpu_temp": 80.0}}}}
	for i := 0; i < 3; i++ {
		if len(a.observe(ev, time.Now())) != 1 {
			t.Fatalf("repeat trigger did not fire on observation %d", i)
		}
	}
}

func TestBecomesTriggersNeedToSeeTheChange(t *testing.T) {
	a := enabledAutomation(t, Trigger{Type: TriggerMachineConnectivity, Event: "offline"})
	snap := func(online bool) Event {
		return Event{Kind: KindMachinesSnapshot, Machines: map[string]MachineState{"m": {Name: "m", Online: online}}}
	}
	now := time.Now()
	if len(a.observe(snap(false), now)) != 0 {
		t.Fatal("a machine offline when first seen should not count as going offline")
	}
	a.observe(snap(true), now)
	if len(a.observe(snap(false), now)) != 1 {
		t.Fatal("going offline should fire")
	}
}

func TestDiscreteTriggerFilters(t *testing.T) {
	a := enabledAutomation(t, Trigger{Type: TriggerDeploymentStatus, Deployment: "web", To: []string{"Critical"}})
	ev := func(name, to string) Event {
		return Event{Kind: TriggerDeploymentStatus, Data: map[string]any{"namespace": "default", "deployment": name, "from": "Healthy", "to": to}}
	}
	if len(a.observe(ev("web", "Critical"), time.Now())) != 1 {
		t.Fatal("should match")
	}
	if len(a.observe(ev("web", "Scaling Up"), time.Now())) != 0 || len(a.observe(ev("api", "Critical"), time.Now())) != 0 {
		t.Fatal("should not match")
	}
	a.Disable()
	if len(a.observe(ev("web", "Critical"), time.Now())) != 0 {
		t.Fatal("disabled automations should not fire")
	}
}

func TestConditions(t *testing.T) {
	ctx := Context{Data: map[string]any{
		"event":       map[string]any{"deployment": "web", "value": 91.5},
		"deployments": map[string]any{"default": map[string]any{"web": map[string]any{"ready_replicas": 3.0}}},
	}}
	now := time.Date(2026, 12, 16, 10, 0, 0, 0, time.UTC) // a Wednesday
	cs := Conditions{Match: "all", Items: []Condition{
		{Type: "compare", Variable: "deployments.default.web.ready_replicas", Op: OperatorLessThan, Value: 5.0},
		{Type: "compare", Variable: "event.deployment", Op: OperatorEquals, Value: "web"},
		{Type: "time_window", From: "09:00", To: "18:00", Weekdays: []int{1, 2, 3, 4, 5}},
	}}
	if ok, err := cs.Evaluate(ctx, now); !ok || err != nil {
		t.Fatalf("all: %v %v", ok, err)
	}
	cs.Items[1].Not = true
	if ok, _ := cs.Evaluate(ctx, now); ok {
		t.Fatal("negated equals should fail")
	}
	cs.Match = "any"
	if ok, _ := cs.Evaluate(ctx, now); !ok {
		t.Fatal("any should pass")
	}
	night := Condition{Type: "time_window", From: "22:00", To: "06:00"}
	if ok, _ := night.Evaluate(ctx, time.Date(2026, 12, 16, 23, 0, 0, 0, time.UTC)); !ok {
		t.Fatal("window wrapping midnight")
	}
	if _, err := (Condition{Type: "compare", Variable: "nope", Op: OperatorEquals, Value: 1}).Evaluate(ctx, now); err == nil {
		t.Fatal("missing variable should be an error")
	}
}

func TestRenderTemplate(t *testing.T) {
	ctx := Context{Data: map[string]any{"event": map[string]any{"deployment": "web-api", "value": 91.456, "replicas": 3.0}}}
	got := renderTemplate("{{ event.deployment }} at {{event.value}}% x{{ event.replicas }} {{ event.missing }}", ctx)
	if got != "web-api at 91.46% x3 {{ event.missing }}" {
		t.Fatalf("got %q", got)
	}
}

func TestExecuteCooldownConditionsAndFailures(t *testing.T) {
	var mu sync.Mutex
	var calls []string
	runConsoleAction = func(a *AutomationData, action Action, event map[string]any, dryRun, manual bool) (string, error) {
		mu.Lock()
		defer mu.Unlock()
		calls = append(calls, action.Type)
		if action.Type == "deployment.restart" {
			return "", errTest
		}
		return "ok " + action.Type, nil
	}
	a := newAutomation(AutomationData{
		ID: "x", Name: "x", Trigger: Trigger{Type: TriggerManual}, CooldownSeconds: 3600,
		Actions: []Action{{Type: "deployment.scale"}, {Type: "deployment.restart"}, {Type: "deployment.stop"}},
	})
	run := a.execute("test", map[string]any{}, false, false)
	if run.Outcome != OutcomeFailed || len(run.Steps) != 3 || run.Steps[2].Outcome != OutcomeSkipped {
		t.Fatalf("run = %+v", run)
	}
	if strings.Join(calls, ",") != "deployment.scale,deployment.restart" {
		t.Fatalf("calls = %v", calls)
	}
	if again := a.execute("test", nil, false, false); again.Outcome != OutcomeSkipped || !strings.Contains(again.Cause, "cooling down") {
		t.Fatalf("cooldown not applied: %+v", again)
	}
	if manual := a.execute("by hand", nil, true, false); manual.Outcome == OutcomeSkipped {
		t.Fatal("manual runs ignore the cooldown")
	}
	dry := a.execute("dry", nil, true, true)
	if !dry.DryRun || dry.Conditions != "met" || len(dry.Steps) != 3 {
		t.Fatalf("dry run = %+v", dry)
	}
	d := a.data()
	if len(d.Runs) != 3 || d.Runs[0].ID != dry.ID {
		t.Fatalf("history = %d runs", len(d.Runs))
	}

	b := newAutomation(AutomationData{ID: "y", Trigger: Trigger{Type: TriggerManual},
		Conditions: Conditions{Items: []Condition{{Type: "compare", Variable: "event.n", Op: OperatorGreaterThan, Value: 5.0}}},
		Actions:    []Action{{Type: "deployment.scale"}}})
	if r := b.execute("t", map[string]any{"n": 1.0}, false, false); r.Outcome != OutcomeSkipped || !strings.Contains(b.data().LastSkip, "conditions not met") {
		t.Fatalf("conditions not checked: %+v", r)
	}
}

type testError string

func (e testError) Error() string { return string(e) }

const errTest = testError("boom")

func TestStoredFormatRoundTrips(t *testing.T) {
	min, max := 1, 6
	d := AutomationData{ID: "z", Version: 2, Name: "n", Trigger: Trigger{Type: TriggerDeploymentMetric, Threshold: 0},
		Actions: []Action{{Type: "deployment.scale", Mode: "increase", Amount: 1, Min: &min, Max: &max}}, Runs: []Run{}}
	data, _ := json.Marshal(d)
	var back AutomationData
	if err := json.Unmarshal(data, &back); err != nil || *back.Actions[0].Max != 6 || back.Trigger.Type != d.Trigger.Type {
		t.Fatalf("%s: %v", data, err)
	}
}

// blockingConsole makes console actions wait for release and records them.
type blockingConsole struct {
	mu      sync.Mutex
	calls   []string
	started chan string
	release chan struct{}
}

func stubBlockingConsole(t *testing.T) *blockingConsole {
	t.Helper()
	bc := &blockingConsole{started: make(chan string, 100), release: make(chan struct{})}
	prev := runConsoleAction
	runConsoleAction = func(a *AutomationData, action Action, event map[string]any, dryRun, manual bool) (string, error) {
		bc.mu.Lock()
		bc.calls = append(bc.calls, fmt.Sprint(event["n"]))
		bc.mu.Unlock()
		bc.started <- fmt.Sprint(event["n"])
		<-bc.release
		return "ok", nil
	}
	t.Cleanup(func() { runConsoleAction = prev })
	return bc
}

func (bc *blockingConsole) callList() []string {
	bc.mu.Lock()
	defer bc.mu.Unlock()
	return append([]string(nil), bc.calls...)
}

// settle waits until no triggered run is waiting or running.
func settle(t *testing.T, a *Automation) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		a.mu.Lock()
		q := a.queued
		a.mu.Unlock()
		if q == 0 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("%d runs still waiting", q)
		}
		time.Sleep(5 * time.Millisecond)
	}
	a.runMu.Lock()
	a.runMu.Unlock()
}

func waitStarted(t *testing.T, bc *blockingConsole) string {
	t.Helper()
	select {
	case n := <-bc.started:
		return n
	case <-time.After(5 * time.Second):
		t.Fatal("no action started")
		return ""
	}
}

func webhookAutomation(t *testing.T, id string) *Automation {
	t.Helper()
	a := newAutomation(AutomationData{ID: id, Name: id, Trigger: Trigger{Type: TriggerWebhook},
		Actions: []Action{{Type: "deployment.restart"}}})
	if err := a.Enable(); err != nil {
		t.Fatal(err)
	}
	return a
}

func TestQueuedRunsAreDroppedWhenDisabled(t *testing.T) {
	bc := stubBlockingConsole(t)
	a := webhookAutomation(t, "q1")
	a.trigger("first", map[string]any{"n": 1})
	waitStarted(t, bc)
	a.trigger("second", map[string]any{"n": 2})
	a.trigger("third", map[string]any{"n": 3})
	a.Disable()
	close(bc.release)
	settle(t, a)
	if got := bc.callList(); len(got) != 1 || got[0] != "1" {
		t.Fatalf("console actions = %v, want only the run already in progress", got)
	}
	if runs := a.data().Runs; len(runs) != 1 {
		t.Fatalf("history has %d runs, want 1", len(runs))
	}
	// a disabled automation does not queue new runs at all
	a.trigger("after", map[string]any{"n": 4})
	settle(t, a)
	if got := bc.callList(); len(got) != 1 {
		t.Fatalf("disabled automation ran: %v", got)
	}
}

func TestQueuedRunsFromBeforeReEnableAreDropped(t *testing.T) {
	bc := stubBlockingConsole(t)
	a := webhookAutomation(t, "q2")
	a.trigger("first", map[string]any{"n": 1})
	waitStarted(t, bc)
	a.trigger("stale", map[string]any{"n": 2})
	a.Disable()
	if err := a.Enable(); err != nil {
		t.Fatal(err)
	}
	a.trigger("fresh", map[string]any{"n": 3})
	close(bc.release)
	settle(t, a)
	if got := strings.Join(bc.callList(), ","); got != "1,3" {
		t.Fatalf("console actions = %s, want 1,3", got)
	}
}

func TestTriggeredRunsAreBounded(t *testing.T) {
	bc := stubBlockingConsole(t)
	a := webhookAutomation(t, "q3")
	a.trigger("first", map[string]any{"n": 0})
	waitStarted(t, bc)
	for i := 1; i <= maxQueuedRuns+3; i++ {
		a.trigger("again", map[string]any{"n": i})
	}
	a.mu.Lock()
	queued, skip := a.queued, a.d.LastSkip
	a.mu.Unlock()
	if queued != maxQueuedRuns || !strings.Contains(skip, "too many runs") {
		t.Fatalf("queued=%d last_skip=%q", queued, skip)
	}
	a.Disable()
	close(bc.release)
	settle(t, a)
}

func TestDeletedAutomationIsNotSavedOrRunAgain(t *testing.T) {
	bc := stubBlockingConsole(t)
	var mu sync.Mutex
	rows := map[string]bool{}
	prevSave, prevDelete := saveAutomation, deleteAutomationRow
	saveAutomation = func(d AutomationData) { mu.Lock(); rows[d.ID] = true; mu.Unlock() }
	deleteAutomationRow = func(id string) { mu.Lock(); delete(rows, id); mu.Unlock() }
	t.Cleanup(func() { saveAutomation, deleteAutomationRow = prevSave, prevDelete })

	a := webhookAutomation(t, "d1")
	a.save()
	a.trigger("first", map[string]any{"n": 1})
	waitStarted(t, bc)
	a.trigger("queued", map[string]any{"n": 2})
	a.Delete()
	close(bc.release)
	settle(t, a)

	mu.Lock()
	exists := rows["d1"]
	mu.Unlock()
	if exists {
		t.Fatal("the run in progress re-created the deleted automation's row")
	}
	if got := bc.callList(); len(got) != 1 {
		t.Fatalf("console actions = %v, want only the run already in progress", got)
	}
	if err := a.Enable(); err == nil {
		t.Fatal("a deleted automation must not be enabled again")
	}
	if r := a.execute("by hand", map[string]any{"n": 3}, true, false); r.Outcome != OutcomeSkipped {
		t.Fatalf("a deleted automation ran by hand: %+v", r)
	}
	a.save()
	mu.Lock()
	exists = rows["d1"]
	mu.Unlock()
	if exists {
		t.Fatal("save re-created a deleted automation")
	}
}

func TestDisableStopsRemainingSteps(t *testing.T) {
	bc := stubBlockingConsole(t)
	a := newAutomation(AutomationData{ID: "s1", Trigger: Trigger{Type: TriggerWebhook},
		Actions: []Action{{Type: "deployment.restart"}, {Type: "deployment.stop"}}})
	if err := a.Enable(); err != nil {
		t.Fatal(err)
	}
	a.trigger("first", map[string]any{"n": 1})
	waitStarted(t, bc)
	a.Disable()
	close(bc.release)
	settle(t, a)
	runs := a.data().Runs
	if len(runs) != 1 || len(runs[0].Steps) != 2 || runs[0].Steps[1].Outcome != OutcomeSkipped || len(bc.callList()) != 1 {
		t.Fatalf("runs = %+v, calls = %v", runs, bc.callList())
	}
}

func TestOnceScheduleRunsThenDisables(t *testing.T) {
	var mu sync.Mutex
	var manualFlags []bool
	prev := runConsoleAction
	runConsoleAction = func(a *AutomationData, action Action, event map[string]any, dryRun, manual bool) (string, error) {
		mu.Lock()
		manualFlags = append(manualFlags, manual)
		mu.Unlock()
		return "ok", nil
	}
	t.Cleanup(func() { runConsoleAction = prev })
	a := newAutomation(AutomationData{ID: "o1", Trigger: Trigger{Type: TriggerScheduleOnce, At: time.Now().Add(time.Second).Unix()},
		Actions: []Action{{Type: "deployment.restart"}}})
	if err := a.Enable(); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(5 * time.Second)
	for a.data().Enabled {
		if time.Now().After(deadline) {
			t.Fatal("the one-off schedule did not fire")
		}
		time.Sleep(10 * time.Millisecond)
	}
	mu.Lock()
	defer mu.Unlock()
	if len(manualFlags) != 1 || manualFlags[0] {
		t.Fatalf("console actions = %v, want one triggered run", manualFlags)
	}
	if runs := a.data().Runs; len(runs) != 1 || runs[0].Outcome != OutcomeSucceeded {
		t.Fatalf("runs = %+v", runs)
	}
}

func TestPlaintextWebhookTokenIsHashedOnLoad(t *testing.T) {
	var d AutomationData
	if err := json.Unmarshal([]byte(`{"id":"w","version":2,"trigger":{"type":"webhook","token":"secret"},"actions":[]}`), &d); err != nil {
		t.Fatal(err)
	}
	a := newAutomation(d)
	out, _ := json.Marshal(a.data())
	// sha256("secret")
	want := "2bb80d537b1da3e38bd30361aa855686bde0eacd7162fef6a25fe97bf527a25b"
	if a.d.Trigger.Token != "" || a.d.Trigger.TokenHash != want || strings.Contains(string(out), `"token":`) {
		t.Fatalf("token not hashed: %s", out)
	}
	hashed := newAutomation(AutomationData{ID: "h", Trigger: Trigger{Type: "webhook", TokenHash: want}})
	if hashed.d.Trigger.TokenHash != want {
		t.Fatalf("token hash changed: %q", hashed.d.Trigger.TokenHash)
	}
}
