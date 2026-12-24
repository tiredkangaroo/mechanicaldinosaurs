package main

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"reflect"
	"regexp"
	"strings"
	"time"
)

// Context is the data conditions and templates can read: the trigger's event, the
// latest observed state of deployments, machines and VMs, the automation and the time.
// The automation builder suggests these from console/automation_variables.py; keep it in step.
type Context struct {
	Data map[string]any
}

// Get reads a dotted path such as "event.deployment" or "machines.pineapple.cpu_temp".
func (c *Context) Get(key string) (any, bool) {
	var current any = c.Data
	for _, part := range strings.Split(key, ".") {
		value := reflect.ValueOf(current)
		if value.Kind() != reflect.Map {
			return nil, false
		}
		next := value.MapIndex(reflect.ValueOf(part))
		if !next.IsValid() {
			return nil, false
		}
		current = next.Interface()
	}
	return current, true
}

func newContext(a *AutomationData, event map[string]any, now time.Time) Context {
	deployments, machines, vms := currentState.views()
	if event == nil {
		event = map[string]any{}
	}
	return Context{Data: map[string]any{
		"event":         event,
		"automation":    map[string]any{"id": a.ID, "name": a.Name},
		"deployments":   deployments,
		"machines":      machines,
		"machines_info": machines, // name used by automations made before version 2
		"vms":           vms,
		"time": map[string]any{
			"unix":    now.Unix(),
			"iso":     now.UTC().Format(time.RFC3339),
			"hour":    now.UTC().Hour(),
			"minute":  now.UTC().Minute(),
			"weekday": isoWeekday(now.UTC()),
		},
	}}
}

func isoWeekday(t time.Time) int {
	if t.Weekday() == time.Sunday {
		return 7
	}
	return int(t.Weekday())
}

var varRegex = regexp.MustCompile(`\{\{\s*([a-zA-Z0-9_./-]+)\s*\}\}`)

// renderTemplate replaces {{ path }} with values from the context. Maps and lists are
// written as JSON; unknown variables are left as they are.
func renderTemplate(body string, ctx Context) string {
	return varRegex.ReplaceAllStringFunc(body, func(match string) string {
		name := varRegex.FindStringSubmatch(match)[1]
		value, ok := ctx.Get(name)
		if !ok {
			slog.Warn("template variable not found", "variable", name)
			return match
		}
		return formatValue(value)
	})
}

func formatValue(value any) string {
	switch value.(type) {
	case nil:
		return ""
	case map[string]any, []any, []map[string]any:
		data, err := json.Marshal(value)
		if err == nil {
			return string(data)
		}
	case float64:
		v := value.(float64)
		if v == float64(int64(v)) {
			return fmt.Sprintf("%d", int64(v))
		}
		return fmt.Sprintf("%.2f", v)
	}
	return fmt.Sprintf("%v", value)
}
