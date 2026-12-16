package main

import (
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"time"
)

type Operator string

const (
	OperatorEquals             Operator = "equals"
	OperatorGreaterThan        Operator = "greater than"
	OperatorLessThan           Operator = "less than"
	OperatorGreaterThanOrEqual Operator = "greater than or equal"
	OperatorLessThanOrEqual    Operator = "less than or equal"
	OperatorContains           Operator = "contains"
	OperatorStartsWith         Operator = "starts with"
	OperatorEndsWith           Operator = "ends with"
	OperatorRegexMatch         Operator = "regex match"
)

// Evaluate reports whether the conditions hold. No conditions always hold.
func (cs Conditions) Evaluate(ctx Context, now time.Time) (bool, error) {
	if len(cs.Items) == 0 {
		return true, nil
	}
	any := cs.Match == "any"
	for i, c := range cs.Items {
		ok, err := c.Evaluate(ctx, now)
		if err != nil {
			return false, fmt.Errorf("condition %d (%s): %w", i+1, c.String(), err)
		}
		if any && ok {
			return true, nil
		}
		if !any && !ok {
			return false, nil
		}
	}
	return !any, nil
}

func (c Condition) String() string {
	var s string
	if c.Type == "time_window" {
		s = fmt.Sprintf("time between %s and %s", c.From, c.To)
	} else {
		s = fmt.Sprintf("%s %s %v", c.Variable, c.Op, c.Value)
	}
	if c.Not {
		return "NOT (" + s + ")"
	}
	return s
}

func (c Condition) Evaluate(ctx Context, now time.Time) (bool, error) {
	var result bool
	var err error
	if c.Type == "time_window" {
		result, err = c.inTimeWindow(now)
	} else {
		result, err = c.compare(ctx)
	}
	if err != nil {
		return false, err
	}
	return result != c.Not, nil
}

func parseClock(s string) (int, error) {
	t, err := time.Parse("15:04", strings.TrimSpace(s))
	if err != nil {
		return 0, fmt.Errorf("time %q must look like 09:30", s)
	}
	return t.Hour()*60 + t.Minute(), nil
}

func (c Condition) inTimeWindow(now time.Time) (bool, error) {
	loc, err := loadLocation(c.Timezone)
	if err != nil {
		return false, err
	}
	local := now.In(loc)
	if len(c.Weekdays) > 0 {
		day := isoWeekday(local)
		found := false
		for _, d := range c.Weekdays {
			found = found || d == day
		}
		if !found {
			return false, nil
		}
	}
	if c.From == "" && c.To == "" {
		return true, nil
	}
	from, err := parseClock(c.From)
	if err != nil {
		return false, err
	}
	to, err := parseClock(c.To)
	if err != nil {
		return false, err
	}
	minute := local.Hour()*60 + local.Minute()
	if from <= to {
		return minute >= from && minute < to, nil
	}
	return minute >= from || minute < to, nil // wraps past midnight
}

func loadLocation(name string) (*time.Location, error) {
	if name == "" {
		return time.UTC, nil
	}
	loc, err := time.LoadLocation(name)
	if err != nil {
		return nil, fmt.Errorf("unknown time zone %q", name)
	}
	return loc, nil
}

func (c Condition) compare(ctx Context) (bool, error) {
	value, ok := ctx.Get(c.Variable)
	if !ok {
		return false, fmt.Errorf("variable not found: %s", c.Variable)
	}
	if value == nil {
		return false, fmt.Errorf("%s has no value right now", c.Variable)
	}

	switch c.Op {
	case OperatorGreaterThan, OperatorLessThan, OperatorGreaterThanOrEqual, OperatorLessThanOrEqual:
		a, errA := num(value)
		b, errB := num(c.Value)
		if errA != nil || errB != nil {
			return false, fmt.Errorf("%s needs numbers, got %v and %v", c.Op, value, c.Value)
		}
		switch c.Op {
		case OperatorGreaterThan:
			return a > b, nil
		case OperatorLessThan:
			return a < b, nil
		case OperatorGreaterThanOrEqual:
			return a >= b, nil
		default:
			return a <= b, nil
		}
	case OperatorEquals:
		if a, err := num(value); err == nil {
			if b, err := num(c.Value); err == nil {
				return a == b, nil
			}
		}
		if a, ok := value.(bool); ok {
			if b, ok := c.Value.(bool); ok {
				return a == b, nil
			}
		}
		return fmt.Sprint(value) == fmt.Sprint(c.Value), nil
	case OperatorContains, OperatorStartsWith, OperatorEndsWith, OperatorRegexMatch:
		a, b := fmt.Sprint(value), fmt.Sprint(c.Value)
		switch c.Op {
		case OperatorContains:
			return strings.Contains(a, b), nil
		case OperatorStartsWith:
			return strings.HasPrefix(a, b), nil
		case OperatorEndsWith:
			return strings.HasSuffix(a, b), nil
		default:
			matched, err := regexp.MatchString(b, a)
			if err != nil {
				return false, fmt.Errorf("invalid regex: %v", err)
			}
			return matched, nil
		}
	}
	return false, fmt.Errorf("unsupported operator: %q", c.Op)
}

func num(a any) (float64, error) {
	switch a := a.(type) {
	case int:
		return float64(a), nil
	case int32:
		return float64(a), nil
	case int64:
		return float64(a), nil
	case uint:
		return float64(a), nil
	case uint32:
		return float64(a), nil
	case uint64:
		return float64(a), nil
	case float32:
		return float64(a), nil
	case float64:
		return a, nil
	case string:
		return strconv.ParseFloat(strings.TrimSpace(a), 64)
	}
	return 0, fmt.Errorf("not a number: %T", a)
}
