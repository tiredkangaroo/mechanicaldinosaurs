package processes

import (
	"context"
	"os"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

func TestCompare(t *testing.T) {
	start := time.Unix(1000, 0)
	one := func(started int64, cpu float64, read, wrote uint64) reading {
		return reading{process: server.Process{PID: 1}, started: started, cpuSeconds: cpu, hasDisk: true, read: read, wrote: wrote}
	}
	for name, test := range map[string]struct {
		before, now      map[int32]reading
		cpu, read, wrote float64
	}{
		"since the last reading": {map[int32]reading{1: one(5, 10, 100, 1000)}, map[int32]reading{1: one(5, 14, 300, 1000)}, 50, 100, 0},
		"new process":            {nil, map[int32]reading{1: one(5, 2, 20, 40)}, 25, 10, 20},
		"same pid, new process":  {map[int32]reading{1: one(5, 500, 900, 900)}, map[int32]reading{1: one(9, 2, 20, 40)}, 25, 10, 20},
		"never above 100":        {nil, map[int32]reading{1: one(5, 50, 0, 0)}, 100, 0, 0},
	} {
		t.Run(name, func(t *testing.T) {
			list := compare(snapshot{start, test.before}, snapshot{start.Add(2 * time.Second), test.now}, 4)
			if len(list) != 1 {
				t.Fatalf("got %d processes", len(list))
			}
			if p := list[0]; p.CPUPercent != test.cpu || *p.DiskRead != test.read || *p.DiskWrite != test.wrote {
				t.Errorf("got cpu %v, read %v, write %v", p.CPUPercent, *p.DiskRead, *p.DiskWrite)
			}
		})
	}

	unknown := map[int32]reading{1: {started: 5}}
	if p := compare(snapshot{start, unknown}, snapshot{start.Add(time.Second), unknown}, 1)[0]; p.DiskRead != nil || p.DiskWrite != nil {
		t.Error("disk use that can't be read should be unknown, not 0")
	}
}

func TestListReadsOnlyWhenNeeded(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		reads := 0
		s := &Sampler{read: func(context.Context) (map[int32]reading, error) {
			reads++
			return map[int32]reading{1: {started: 1}}, nil
		}}
		list := func(wantReads int, wantWait time.Duration) {
			t.Helper()
			began := time.Now()
			if _, err := s.List(t.Context()); err != nil {
				t.Fatal(err)
			}
			if reads != wantReads || time.Since(began) != wantWait {
				t.Errorf("got %d reads in %s, want %d in %s", reads, time.Since(began), wantReads, wantWait)
			}
		}
		list(2, shortestWindow) // nothing to compare with yet
		list(2, 0)              // just measured
		time.Sleep(5 * time.Second)
		list(3, 0)
		time.Sleep(time.Minute)
		list(5, shortestWindow) // the last reading is too old
	})
}

func TestReadAll(t *testing.T) {
	readings, err := readAll(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	own, ok := readings[int32(os.Getpid())]
	if !ok {
		t.Fatal("this process isn't in the list")
	}
	if own.process.Name == "" || own.process.Command == "" || own.process.User == "" || own.process.Memory == 0 || own.started == 0 {
		t.Errorf("incomplete: %+v", own)
	}
}

func TestShorten(t *testing.T) {
	if got := shorten(strings.Repeat("é", maxCommand+1)); got != strings.Repeat("é", maxCommand)+"…" {
		t.Errorf("got %q", got)
	}
}
