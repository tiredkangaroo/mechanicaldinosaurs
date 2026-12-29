// Package processes tells what runs on this machine and how much of it each process uses.
package processes

import (
	"context"
	"os/user"
	"runtime"
	"strconv"
	"sync"
	"time"

	"github.com/labstack/echo/v4"
	"github.com/shirou/gopsutil/v4/mem"
	"github.com/shirou/gopsutil/v4/process"
	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

const (
	// CPU and disk use are measured between two readings. Nothing is read while nobody
	// asks, so the first request waits this long for a second reading.
	shortestWindow = time.Second
	// An older reading would hide what is going on now.
	longestWindow = 15 * time.Second

	maxCommand = 500 // characters
)

// reading is what the kernel says about a process at one moment. CPU time and disk use
// are totals since the process started.
type reading struct {
	process     server.Process
	started     int64 // tells a process from an earlier one with the same PID
	cpuSeconds  float64
	hasDisk     bool
	read, wrote uint64
}

type snapshot struct {
	at       time.Time
	readings map[int32]reading
}

// Sampler lists the processes. It remembers the last reading to compare the next one with.
type Sampler struct {
	read func(context.Context) (map[int32]reading, error)

	mu     sync.Mutex
	last   snapshot
	result []server.Process // of the last comparison
}

func New() *Sampler {
	// otherwise it's read again for every process, and could differ between two readings
	process.EnableBootTimeCache(true)
	return &Sampler{read: readAll}
}

// List returns the processes, with what they used since the last call or, if that was too
// long ago, during a second from now.
func (s *Sampler) List(ctx context.Context) ([]server.Process, error) {
	s.mu.Lock()
	defer s.mu.Unlock()

	age := time.Since(s.last.at)
	if age < shortestWindow && s.result != nil {
		return s.result, nil
	}
	if age > longestWindow {
		s.result = nil
		first, err := s.snapshot(ctx)
		if err != nil {
			return nil, err
		}
		s.last = first
		age = 0
	}
	if wait := shortestWindow - age; wait > 0 {
		select {
		case <-time.After(wait):
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	now, err := s.snapshot(ctx)
	if err != nil {
		return nil, err
	}
	s.result = compare(s.last, now, runtime.NumCPU())
	s.last = now
	return s.result, nil
}

func (s *Sampler) snapshot(ctx context.Context) (snapshot, error) {
	at := time.Now()
	readings, err := s.read(ctx)
	return snapshot{at: at, readings: readings}, err
}

func compare(before, now snapshot, cpus int) []server.Process {
	seconds := now.at.Sub(before.at).Seconds()
	list := make([]server.Process, 0, len(now.readings))
	for pid, current := range now.readings {
		// A process that wasn't there before used all it has used since then.
		previous := before.readings[pid]
		if previous.started != current.started {
			previous = reading{hasDisk: true}
		}
		p := current.process
		p.CPUPercent = min(100, 100*max(0, current.cpuSeconds-previous.cpuSeconds)/seconds/float64(cpus))
		if current.hasDisk && previous.hasDisk {
			p.DiskRead = rate(previous.read, current.read, seconds)
			p.DiskWrite = rate(previous.wrote, current.wrote, seconds)
		}
		list = append(list, p)
	}
	return list
}

func rate(before, now uint64, seconds float64) *float64 {
	var perSecond float64
	if now > before {
		perSecond = float64(now-before) / seconds
	}
	return &perSecond
}

func readAll(ctx context.Context) (map[int32]reading, error) {
	running, err := process.ProcessesWithContext(ctx)
	if err != nil {
		return nil, err
	}
	users := map[uint32]string{}
	readings := make(map[int32]reading, len(running))
	for _, p := range running {
		times, err := p.TimesWithContext(ctx)
		if err != nil {
			continue // it's gone, or it isn't ours to look at
		}
		r := reading{process: server.Process{PID: p.Pid}, cpuSeconds: times.User + times.System}
		r.started, _ = p.CreateTimeWithContext(ctx)
		r.process.Name, _ = p.NameWithContext(ctx)
		command, _ := p.CmdlineWithContext(ctx)
		r.process.Command = shorten(command)
		if uids, err := p.UidsWithContext(ctx); err == nil && len(uids) > 0 {
			r.process.User = userName(users, uids[0])
		}
		if memory, err := p.MemoryInfoWithContext(ctx); err == nil {
			r.process.Memory = memory.RSS
		}
		if io, err := p.IOCountersWithContext(ctx); err == nil {
			r.hasDisk = true
			// what reached storage, unlike ReadBytes, which counts pipes, sockets and the cache
			r.read, r.wrote = io.DiskReadBytes, io.DiskWriteBytes
		}
		readings[p.Pid] = r
	}
	return readings, ctx.Err()
}

func shorten(command string) string {
	if characters := []rune(command); len(characters) > maxCommand {
		return string(characters[:maxCommand]) + "…"
	}
	return command
}

func userName(known map[uint32]string, uid uint32) string {
	if name, ok := known[uid]; ok {
		return name
	}
	id := strconv.FormatUint(uint64(uid), 10)
	name := id // users of containers often don't exist on the machine
	if found, err := user.LookupId(id); err == nil {
		name = found.Username
	}
	known[uid] = name
	return name
}

// RegisterRoutes adds the endpoint the console shows processes with.
func RegisterRoutes(api *echo.Group, s *Sampler) {
	server.Handle(api, server.ListProcessesRequest, func(c echo.Context, _ struct{}) (*server.ProcessList, error) {
		list, err := s.List(c.Request().Context())
		if err != nil {
			return nil, err
		}
		result := &server.ProcessList{Processes: list}
		if memory, err := mem.VirtualMemoryWithContext(c.Request().Context()); err == nil {
			result.MemoryCapacity = memory.Total
		}
		return result, nil
	})
}
