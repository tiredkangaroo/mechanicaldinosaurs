package vms

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"

	"github.com/tiredkangaroo/mechanicaldinosaurs/daemon/launch"
	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
	"libvirt.org/go/libvirt"
)

// Hypervisor makes the VMs of the launch package.
type Hypervisor struct{}

var _ launch.Hypervisor = Hypervisor{}

func (Hypervisor) MaxVCPUs() uint { return MAX_VCPU }

func (Hypervisor) CheckSize(config server.VMConfig) error { return validateSize(&config) }

func (Hypervisor) Create(spec launch.VMSpec, beforeStart func() error) error {
	config := spec.Config
	if err := validateSize(&config); err != nil {
		return err
	}
	_, err := createVM(&config, spec.BootMedia, spec.ExtraMedia, beforeStart, func(diskPath string) error {
		if spec.BaseImage == "" {
			return createDisk(diskPath, config.DiskGiB)
		}
		// only holds what differs from the image, so it is made in no time
		return qemuImg("create", "-f", "qcow2", "-F", "qcow2", "-b", spec.BaseImage, diskPath, fmt.Sprintf("%dG", config.DiskGiB))
	})
	return err
}

func (Hypervisor) Status(name string) (string, error) {
	status, err := GetVMStatus(name)
	return status, noVM(err)
}

func (Hypervisor) Delete(name string) error { return noVM(DeleteVM(name)) }

func (Hypervisor) SaveDisk(name, path string) error {
	if err := qemuImg("convert", "-O", "qcow2", filepath.Join(dataDir, "disks", name+".qcow2"), path); err != nil {
		return err
	}
	return os.Chmod(path, 0644)
}

func noVM(err error) error {
	if errors.Is(err, libvirt.ERR_NO_DOMAIN) {
		return launch.ErrNoVM
	}
	return err
}

func qemuImg(args ...string) error {
	if out, err := exec.Command("qemu-img", args...).CombinedOutput(); err != nil {
		return fmt.Errorf("qemu-img %s: %s: %w", args[0], out, err)
	}
	return nil
}
