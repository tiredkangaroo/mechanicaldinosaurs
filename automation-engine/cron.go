package main

import (
	"fmt"
	"strconv"
	"strings"
	"time"
)

// Schedule is a parsed 5-field cron expression: minute hour day-of-month month day-of-week.
// Fields take *, numbers, ranges (1-5), steps (*/15, 0-30/5) and lists (1,3,5); day of week
// is 0-7 with 0 and 7 both Sunday. @hourly, @daily, @weekly, @monthly and @yearly work too.
type Schedule struct {
	minute, hour, dom, month, dow [64]bool
	domAny, dowAny                bool
}

var cronAliases = map[string]string{
	"@hourly":   "0 * * * *",
	"@daily":    "0 0 * * *",
	"@midnight": "0 0 * * *",
	"@weekly":   "0 0 * * 0",
	"@monthly":  "0 0 1 * *",
	"@yearly":   "0 0 1 1 *",
	"@annually": "0 0 1 1 *",
}

func ParseCron(expr string) (*Schedule, error) {
	expr = strings.TrimSpace(expr)
	if alias, ok := cronAliases[strings.ToLower(expr)]; ok {
		expr = alias
	}
	fields := strings.Fields(expr)
	if len(fields) != 5 {
		return nil, fmt.Errorf("cron expression %q needs 5 fields (minute hour day month weekday)", expr)
	}
	s := &Schedule{domAny: fields[2] == "*", dowAny: fields[4] == "*"}
	specs := []struct {
		field    string
		into     *[64]bool
		min, max int
		name     string
	}{
		{fields[0], &s.minute, 0, 59, "minute"},
		{fields[1], &s.hour, 0, 23, "hour"},
		{fields[2], &s.dom, 1, 31, "day of month"},
		{fields[3], &s.month, 1, 12, "month"},
		{fields[4], &s.dow, 0, 7, "day of week"},
	}
	for _, spec := range specs {
		if err := parseCronField(spec.field, spec.into, spec.min, spec.max); err != nil {
			return nil, fmt.Errorf("cron %s: %w", spec.name, err)
		}
	}
	if s.dow[7] {
		s.dow[0] = true
	}
	return s, nil
}

func parseCronField(field string, into *[64]bool, min, max int) error {
	for _, part := range strings.Split(field, ",") {
		step := 1
		if base, stepStr, ok := strings.Cut(part, "/"); ok {
			n, err := strconv.Atoi(stepStr)
			if err != nil || n <= 0 {
				return fmt.Errorf("bad step %q", stepStr)
			}
			step, part = n, base
		}
		lo, hi := min, max
		if part != "*" {
			loStr, hiStr, isRange := strings.Cut(part, "-")
			var err error
			if lo, err = strconv.Atoi(loStr); err != nil {
				return fmt.Errorf("bad value %q", part)
			}
			hi = lo
			if isRange {
				if hi, err = strconv.Atoi(hiStr); err != nil {
					return fmt.Errorf("bad value %q", part)
				}
			} else if step > 1 {
				hi = max // "5/15" means 5, 20, 35, 50
			}
		}
		if lo < min || hi > max || lo > hi {
			return fmt.Errorf("%q is outside %d-%d", part, min, max)
		}
		for v := lo; v <= hi; v += step {
			into[v] = true
		}
	}
	return nil
}

// Next returns the first time after t that matches, in t's location.
func (s *Schedule) Next(t time.Time) time.Time {
	t = t.Truncate(time.Minute).Add(time.Minute)
	// at most about five years of minutes, which covers "29 February"
	for i := 0; i < 5*366*24*60; i++ {
		if !s.month[int(t.Month())] {
			t = time.Date(t.Year(), t.Month()+1, 1, 0, 0, 0, 0, t.Location())
			continue
		}
		if !s.dayMatches(t) {
			t = time.Date(t.Year(), t.Month(), t.Day()+1, 0, 0, 0, 0, t.Location())
			continue
		}
		if !s.hour[t.Hour()] {
			// time.Date rather than Truncate, which rounds in UTC and so breaks in
			// zones with a half-hour offset
			t = time.Date(t.Year(), t.Month(), t.Day(), t.Hour()+1, 0, 0, 0, t.Location())
			continue
		}
		if !s.minute[t.Minute()] {
			t = t.Add(time.Minute)
			continue
		}
		return t
	}
	return time.Time{}
}

func (s *Schedule) dayMatches(t time.Time) bool {
	dom, dow := s.dom[t.Day()], s.dow[int(t.Weekday())]
	switch {
	case s.domAny && s.dowAny:
		return true
	case s.domAny:
		return dow
	case s.dowAny:
		return dom
	default:
		return dom || dow // standard cron: either restricted field may match
	}
}
