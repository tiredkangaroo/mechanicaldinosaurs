package netlog

import (
	"bytes"
	"encoding/binary"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"time"

	"github.com/cilium/ebpf"
	"github.com/cilium/ebpf/link"
	"github.com/cilium/ebpf/perf"
	"github.com/cilium/ebpf/rlimit"
	"golang.org/x/sys/unix"
)

// kernelCapture is the programs in program.go, attached to the root control group so that
// they see every socket. The kernel detaches them when the daemon exits, however it does.
type kernelCapture struct {
	flowMap, packetMap *ebpf.Map
	programs           []*ebpf.Program
	links              []link.Link
	reader             *perf.Reader
}

func openCapture() (_ capture, err error) {
	var fs unix.Statfs_t
	if err := unix.Statfs(cgroupRoot, &fs); err != nil || fs.Type != unix.CGROUP2_SUPER_MAGIC {
		return nil, errors.New("this machine doesn't use cgroup v2")
	}
	if err := rlimit.RemoveMemlock(); err != nil { // only needed before Linux 5.11
		slog.Debug("could not raise the locked memory limit", "error", err)
	}

	c := &kernelCapture{}
	defer func() {
		if err != nil {
			c.Close()
			if errors.Is(err, os.ErrPermission) {
				err = fmt.Errorf("the daemon has to run as root to see network traffic: %w", err)
			}
		}
	}()
	c.flowMap, err = ebpf.NewMap(&ebpf.MapSpec{
		Name: "md_flows", Type: ebpf.LRUHash, KeySize: flowKeySize, ValueSize: flowValueSize, MaxEntries: maxFlows,
	})
	if err != nil {
		return nil, fmt.Errorf("create the connection table: %w", err)
	}
	c.packetMap, err = ebpf.NewMap(&ebpf.MapSpec{Name: "md_packets", Type: ebpf.PerfEventArray})
	if err != nil {
		return nil, fmt.Errorf("create the packet buffer: %w", err)
	}
	c.reader, err = perf.NewReader(c.packetMap, 128<<10)
	if err != nil {
		return nil, fmt.Errorf("open the packet buffer: %w", err)
	}
	for _, direction := range []struct {
		name   string
		attach ebpf.AttachType
	}{
		{"md_ingress", ebpf.AttachCGroupInetIngress},
		{"md_egress", ebpf.AttachCGroupInetEgress},
	} {
		egress := direction.attach == ebpf.AttachCGroupInetEgress
		program, err := ebpf.NewProgram(&ebpf.ProgramSpec{
			Name: direction.name, Type: ebpf.CGroupSKB, AttachType: direction.attach,
			Instructions: watchProgram(egress, c.flowMap.FD(), c.packetMap.FD()),
			License:      "GPL", // the kernel requires it for some of the functions used
		})
		if err != nil {
			return nil, fmt.Errorf("load %s: %w", direction.name, err)
		}
		c.programs = append(c.programs, program)
		attached, err := link.AttachCgroup(link.CgroupOptions{Path: cgroupRoot, Attach: direction.attach, Program: program})
		if err != nil {
			return nil, fmt.Errorf("attach %s: %w", direction.name, err)
		}
		c.links = append(c.links, attached)
	}
	return c, nil
}

func (c *kernelCapture) flows(yield func(flowKey, flowValue)) error {
	var key flowKey
	var value flowValue
	entries := c.flowMap.Iterate()
	for entries.Next(&key, &value) {
		yield(key, value)
	}
	// a very busy machine can change the table faster than it is read; the rest comes next time
	if err := entries.Err(); err != nil && !errors.Is(err, ebpf.ErrIterationAborted) {
		return err
	}
	return nil
}

func (c *kernelCapture) forget(key flowKey) { _ = c.flowMap.Delete(key) }

func (c *kernelCapture) readPacket() (flowKey, []byte, error) {
	for {
		record, err := c.reader.Read()
		if err != nil {
			return flowKey{}, nil, err
		}
		var key flowKey
		if len(record.RawSample) < flowKeySize { // samples were lost: some names won't be known
			continue
		}
		if err := binary.Read(bytes.NewReader(record.RawSample), binary.NativeEndian, &key); err != nil {
			return flowKey{}, nil, err
		}
		return key, record.RawSample[flowKeySize:], nil
	}
}

func (c *kernelCapture) startedAt(value flowValue) time.Time {
	var now unix.Timespec
	if err := unix.ClockGettime(unix.CLOCK_MONOTONIC, &now); err != nil {
		return time.Now()
	}
	return time.Now().Add(-time.Duration(now.Nano() - int64(value.Started)))
}

func (c *kernelCapture) Close() error {
	for _, l := range c.links {
		l.Close()
	}
	for _, p := range c.programs {
		p.Close()
	}
	if c.reader != nil {
		c.reader.Close()
	}
	c.flowMap.Close()
	c.packetMap.Close()
	return nil
}
