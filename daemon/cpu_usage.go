package main

import (
	"log/slog"
	"math"
	"sync/atomic"
	"time"

	"github.com/shirou/gopsutil/v4/cpu"
)

// cpuUsageWindow is how long each CPU reading covers. Usage jumps around a lot over
// shorter times, which made charts noisy and set off automations for nothing.
const cpuUsageWindow = 5 * time.Second

// cpuUsageSampler measures CPU use in the background, so asking for it doesn't have to wait.
type cpuUsageSampler struct {
	measure func(time.Duration) (float64, error)
	latest  atomic.Uint64 // bits of the last reading
	ready   atomic.Bool
}

var cpuUsage = &cpuUsageSampler{measure: measureCPUUsage}

func measureCPUUsage(window time.Duration) (float64, error) {
	percent, err := cpu.Percent(window, false)
	if err != nil {
		return 0, err
	}
	return percent[0], nil
}

// run measures one window after another, forever.
func (s *cpuUsageSampler) run() {
	for {
		if err := s.sample(cpuUsageWindow); err != nil {
			slog.Warn("could not measure cpu usage", "error", err)
			time.Sleep(cpuUsageWindow) // it fails right away, without waiting for the window
		}
	}
}

func (s *cpuUsageSampler) sample(window time.Duration) error {
	percent, err := s.measure(window)
	if err != nil {
		s.ready.Store(false) // don't keep reporting an old reading
		return err
	}
	s.latest.Store(math.Float64bits(percent))
	s.ready.Store(true)
	return nil
}

// percent is the last reading. Until there is one, it takes a short one.
func (s *cpuUsageSampler) percent() float64 {
	if !s.ready.Load() {
		percent, _ := s.measure(25 * time.Millisecond)
		return percent
	}
	return math.Float64frombits(s.latest.Load())
}
