package vms

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"

	"github.com/tiredkangaroo/mechanicaldinosaurs/daemon/vms/vmspec"
	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
	"libvirt.org/go/libvirt"
)

var goArchToLibvirtArch = map[string]string{
	"amd64": "x86_64",
	"arm64": "aarch64",
}
var goArchToMachineType = map[string]string{
	"amd64": "q35",
	"arm64": "virt",
}

func CreateVM(config *server.VMConfig) (int, error) {
	if err := validateConfig(config); err != nil {
		return 0, fmt.Errorf("invalid VM config: %w", err)
	}

	// validate that the ISO exists before doing any other work
	isoPath, err := bootFilePath(config.BootFile)
	if err != nil {
		return 0, fmt.Errorf("invalid VM config: %w", err)
	}

	return createVM(config, isoPath, "", nil, func(diskPath string) error {
		return createDisk(diskPath, config.DiskGiB)
	})
}

// createVM makes the VM's disk with makeDisk, then defines and starts the VM. An extra
// ISO can be given besides the one it boots from. beforeStart, if not nil, runs before
// anything is made.
func createVM(config *server.VMConfig, isoPath, extraISOPath string, beforeStart func() error, makeDisk func(diskPath string) error) (int, error) {
	graphicsType, err := vmspec.ValidateGraphicsType(config.GraphicsType)
	if err != nil {
		return 0, err
	}
	config.GraphicsType = graphicsType

	// connect to libvirt
	conn, err := libvirt.NewConnect("qemu:///system")
	if err != nil {
		return 0, fmt.Errorf("connect to hypervisor: %w", err)
	}
	defer conn.Close()

	// making the disk would overwrite the one of a VM that has this name
	if existing, err := conn.LookupDomainByName(config.Name); err == nil {
		existing.Free()
		return 0, fmt.Errorf("there is already a VM named %s", config.Name)
	} else if !errors.Is(err, libvirt.ERR_NO_DOMAIN) {
		return 0, fmt.Errorf("lookup domain: %w", err)
	}
	if beforeStart != nil {
		if err := beforeStart(); err != nil {
			return 0, err
		}
	}

	// create qcow2 disk for the VM
	diskPath := filepath.Join(dataDir, "disks", config.Name+".qcow2")
	if err := os.MkdirAll(filepath.Dir(diskPath), 0755); err != nil {
		return 0, err
	}
	if err := makeDisk(diskPath); err != nil {
		return 0, fmt.Errorf("create disk: %w", err)
	}

	// create and define xml
	xml := buildDomainXML(config, isoPath, extraISOPath, diskPath, config.GraphicsType)
	domain, err := conn.DomainDefineXML(xml)
	if err != nil {
		os.Remove(diskPath)
		return 0, fmt.Errorf("define domain: %w", err)
	}
	defer domain.Free()

	if err := domain.Create(); err != nil { // create and start the VM
		if domain.UndefineFlags(libvirt.DOMAIN_UNDEFINE_NVRAM) != nil {
			domain.Undefine()
		}
		os.Remove(diskPath)
		return 0, fmt.Errorf("start domain: %w", err)
	}

	xmlDesc, err := domain.GetXMLDesc(0)
	if err != nil {
		return 0, fmt.Errorf("get domain XML description: %w", err)
	}
	displayPort, err := displayPortFromXML(xmlDesc)
	if err != nil {
		return 0, fmt.Errorf("parse display port from domain XML: %w", err)
	}

	return displayPort, nil
}

func buildDomainXML(c *server.VMConfig, isoPath, extraISOPath, diskPath, graphicsType string) string {
	var firmwareXML string
	var extraFeatures string
	var diskDevPrefix string
	var diskBus string
	var bootDiskDevice string
	if runtime.GOARCH == "arm64" {
		// slog.Info("enabling UEFI firmware and GICv3 for arm64 VM")
		// for aarch64, we need to specify UEFI firmware
		// libvirt gives each VM its own copy of the nvram template
		firmwareXML = `<loader readonly='yes' type='pflash'>/usr/share/AAVMF/AAVMF_CODE.fd</loader>
  	<nvram template='/usr/share/AAVMF/AAVMF_VARS.fd'/>`
		// and we need to enable some extra features
		extraFeatures = `<gic version='2'/>`
		diskDevPrefix = "vd"
		diskBus = "virtio"
		bootDiskDevice = "disk"
	} else {
		extraFeatures = "<apic/>" // enables amd apic which is cool if on x86_64
		diskDevPrefix = "sd"
		diskBus = "sata"
		bootDiskDevice = "cdrom"
	}
	x := vmspec.DomainXML(vmspec.DomainParams{
		Name:             c.Name,
		MemoryMiB:        c.MemoryMiB,
		VCPUs:            c.VCPUs,
		Arch:             goArchToLibvirtArch[runtime.GOARCH],
		MachineType:      goArchToMachineType[runtime.GOARCH],
		FirmwareXML:      firmwareXML,
		ExtraFeaturesXML: extraFeatures,
		DiskPath:         diskPath,
		DiskDevPrefix:    diskDevPrefix,
		DiskBus:          diskBus,
		BootDiskDevice:   bootDiskDevice,
		ISOPath:          isoPath,
		ExtraISOPath:     extraISOPath,
		DriversISOPath:   filepath.Join(dataDir, "drivers", "virtio-win.iso"),
		GraphicsType:     graphicsType,
	})
	os.WriteFile(filepath.Join(dataDir, c.Name+".xml"), []byte(x), 0644) // for debugging
	return x
}

func createDisk(path string, sizeGiB uint) error {
	// qemu-img must be installed on the host (it's part of qemu-utils i think)
	cmd := exec.Command("qemu-img", "create", "-f", "qcow2", path, fmt.Sprintf("%dG", sizeGiB))
	if out, err := cmd.CombinedOutput(); err != nil {
		return fmt.Errorf("qemu-img create disk: %s: %w", out, err)
	}
	return nil
}

// bootFilePath is where the boot file with this name is, if there is one.
func bootFilePath(name string) (string, error) {
	path, err := vmspec.ResolveInDir(filepath.Join(dataDir, "boot_files"), name)
	if err != nil {
		return "", err
	}
	if _, err := os.Stat(path); err != nil {
		return "", fmt.Errorf("iso not found at %s", path)
	}
	return path, nil
}

func validateConfig(config *server.VMConfig) error {
	if err := vmspec.ValidateFileName(config.BootFile); err != nil {
		return fmt.Errorf("invalid VM boot file: %w", err)
	}
	return validateSize(config)
}

func validateSize(config *server.VMConfig) error {
	if err := vmspec.ValidateVMName(config.Name); err != nil {
		return err
	}
	if err := validateVCPUs(config.VCPUs); err != nil {
		return err
	}
	if err := validateMemory(config.MemoryMiB); err != nil {
		return err
	}
	if _, err := vmspec.ValidateGraphicsType(config.GraphicsType); err != nil {
		return err
	}
	return validateDisk(config.DiskGiB)
}

func validateVCPUs(vcpus uint) error {
	if vcpus < 1 || vcpus > MAX_VCPU {
		return fmt.Errorf("invalid VM vcpus (should be between 1 and %d, inclusive)", MAX_VCPU)
	}
	return nil
}

func validateMemory(memoryMiB uint) error {
	if memoryMiB < 128 || memoryMiB > MAX_MEMORY_MiB {
		return fmt.Errorf("invalid VM memory (should be between 128 MiB and %d MiB)", MAX_MEMORY_MiB)
	}
	return nil
}

func validateDisk(diskGiB uint) error {
	if diskGiB < 1 || diskGiB > MAX_DISK_GiB {
		return fmt.Errorf("invalid VM disk size (should be between 1 GiB and %d GiB)", MAX_DISK_GiB)
	}
	return nil
}
