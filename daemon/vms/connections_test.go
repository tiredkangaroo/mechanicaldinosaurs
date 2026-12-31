package vms

import (
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

// openSockets counts this process's open sockets. Each libvirt connection is one.
func openSockets(t *testing.T) int {
	t.Helper()
	entries, err := os.ReadDir("/proc/self/fd")
	if err != nil {
		t.Fatal(err)
	}
	count := 0
	for _, entry := range entries {
		target, _ := os.Readlink(filepath.Join("/proc/self/fd", entry.Name()))
		if strings.HasPrefix(target, "socket:") {
			count++
		}
	}
	return count
}

// TestConnectionsClose checks that nothing here leaves a libvirt connection open, as
// libvirt stops answering once it has too many. It makes and deletes a VM, so it only
// runs when asked to: as root, on a machine with libvirt and KVM.
func TestConnectionsClose(t *testing.T) {
	if os.Getenv("LIBVIRT_TEST") != "1" {
		t.Skip("set LIBVIRT_TEST=1 to run this against the machine's libvirt")
	}
	const name = "md-connection-test"
	dir, err := os.MkdirTemp("/var/lib/libvirt/images", "md-test-") // where QEMU may read files
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	if err := os.Chmod(dir, 0755); err != nil {
		t.Fatal(err)
	}
	previous := dataDir
	dataDir = dir
	t.Cleanup(func() { dataDir = previous })
	for _, path := range []string{"boot_files/empty.iso", "boot_files/other.iso", "drivers/virtio-win.iso"} {
		path = filepath.Join(dir, path)
		if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, make([]byte, 1<<20), 0644); err != nil {
			t.Fatal(err)
		}
	}

	config := &server.VMConfig{Name: name, VCPUs: 1, MemoryMiB: 256, DiskGiB: 1, BootFile: "empty.iso", GraphicsType: "vnc"}
	created := false
	t.Cleanup(func() {
		if created {
			DeleteVM(name)
		}
	})
	steps := []struct {
		name string
		run  func() error
	}{
		{"create", func() error {
			_, err := createVM(config, filepath.Join(dir, "boot_files/empty.iso"), "", nil, func(path string) error {
				return createDisk(path, config.DiskGiB)
			})
			created = err == nil
			return err
		}},
		{"list", func() error { _, err := ListVMs(); return err }},
		{"get", func() error { _, err := GetVM(name); return err }},
		{"status", func() error { _, err := GetVMStatus(name); return err }},
		{"browser display", func() error {
			conn, err := DialBrowserDisplay(name)
			if err == nil {
				conn.Close()
			}
			return err
		}},
		{"proxy", func() error {
			ours, theirs := net.Pipe()
			ours.Close() // the viewer leaves at once
			return ProxyVM(name, theirs)
		}},
		{"network address", func() error { _, err := DefaultNetworkAddress(); return err }},
		{"restart", func() error { return RestartVM(name, false) }},
		{"stop", func() error { return StopVM(name, false) }},
		{"update", func() error {
			change := server.UpdateVMReq{Name: name, MemoryMiB: 300, DiskGiB: 2, BootFile: "other.iso", GraphicsType: "spice"}
			if err := UpdateVM(change); err != nil {
				return err
			}
			vm, err := GetVM(name)
			if err != nil {
				return err
			}
			want := server.VMConfig{Name: name, VCPUs: 1, MemoryMiB: 300, DiskGiB: 2, BootFile: "other.iso", GraphicsType: "spice"}
			if vm.Config != want {
				return fmt.Errorf("config = %+v, want %+v", vm.Config, want)
			}
			return nil
		}},
		{"start", func() error { return StartVM(name) }},
		{"delete", func() error {
			// a VM that lost its disk can be deleted like any other
			if err := os.Remove(filepath.Join(dir, "disks", name+".qcow2")); err != nil {
				return err
			}
			err := DeleteVM(name)
			created = err != nil
			if err != nil {
				return err
			}
			if _, err := os.Stat(filepath.Join(dir, name+".xml")); !os.IsNotExist(err) {
				return fmt.Errorf("the xml was left behind (stat: %v)", err)
			}
			return nil
		}},
	}
	for _, step := range steps {
		before := openSockets(t)
		if err := step.run(); err != nil {
			t.Errorf("%s: %v", step.name, err)
			if step.name == "create" {
				return
			}
		}
		if after := openSockets(t); after > before {
			t.Errorf("%s left %d connection(s) open", step.name, after-before)
		}
	}
}
