package main

import (
	"errors"
	"testing"
	"time"
)

func TestCPUUsageSampler(t *testing.T) {
	var windows []time.Duration
	value, failure := 10.0, error(nil)
	s := &cpuUsageSampler{measure: func(window time.Duration) (float64, error) {
		windows = append(windows, window)
		return value, failure
	}}

	if got := s.percent(); got != 10 || len(windows) != 1 || windows[0] >= time.Second {
		t.Fatalf("before the first sample: got %v after measuring %v, want a short reading", got, windows)
	}

	value = 40
	if err := s.sample(cpuUsageWindow); err != nil {
		t.Fatal(err)
	}
	value = 99
	if got := s.percent(); got != 40 || len(windows) != 2 {
		t.Fatalf("got %v after measuring %v, want the background reading without measuring again", got, windows)
	}

	failure = errors.New("no /proc/stat")
	if err := s.sample(cpuUsageWindow); err == nil {
		t.Fatal("want the error")
	}
	value, failure = 5, nil
	if got := s.percent(); got != 5 {
		t.Fatalf("after a failed sample: got %v, want a new reading", got)
	}
}
