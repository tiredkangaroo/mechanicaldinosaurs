package vms

import (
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
	isoPath, err := vmspec.ResolveInDir(filepath.Join(dataDir, "boot_files"), config.BootFile)
	if err != nil {
		return 0, fmt.Errorf("invalid VM config: %w", err)
	}
	if _, err := os.Stat(isoPath); err != nil {
		return 0, fmt.Errorf("iso not found at %s", isoPath)
	}

	// create qcow2 disk for the VM
	diskPath := filepath.Join(dataDir, "disks", config.Name+".qcow2")
	if err := createDisk(diskPath, config.DiskGiB); err != nil {
		return 0, fmt.Errorf("create disk: %w", err)
	}

	graphicsType, err := vmspec.ValidateGraphicsType(config.GraphicsType)
	if err != nil {
		return 0, err
	}
	config.GraphicsType = graphicsType

	bridge := dv(config.NetworkBridge, "virbr0") // libvirt's default NAT bridge, unused for now

	// connect to libvirt
	conn, err := libvirt.NewConnect("qemu:///system")
	if err != nil {
		return 0, fmt.Errorf("connect to hypervisor: %w", err)
	}
	defer conn.Close()

	// create and define xml
	xml := buildDomainXML(config, isoPath, diskPath, bridge, config.GraphicsType)
	domain, err := conn.DomainDefineXML(xml)
	if err != nil {
		return 0, fmt.Errorf("define domain: %w", err)
	}

	if err := domain.Create(); err != nil { // create and start the VM
		domain.Undefine()
		os.Remove(diskPath)
		return 0, fmt.Errorf("start domain: %w", err)
	}

	xmlDesc, err := domain.GetXMLDesc(0)
	if err != nil {
		return 0, fmt.Errorf("get domain XML description: %w", err)
	}
	vncPort, err := vncPortFromXML(xmlDesc)
	if err != nil {
		return 0, fmt.Errorf("parse VNC port from domain XML: %w", err)
	}

	return vncPort, nil
}

// note: bridge is unused
func buildDomainXML(c *server.VMConfig, isoPath, diskPath, bridge, graphicsType string) string {
	var firmwareXML string
	var extraFeatures string
	var diskDevPrefix string
	var diskBus string
	var bootDiskDevice string
	if runtime.GOARCH == "arm64" {
		// slog.Info("enabling UEFI firmware and GICv3 for arm64 VM")
		// for aarch64, we need to specify UEFI firmware
		firmwareXML = `<loader readonly='yes' type='pflash'>/usr/share/AAVMF/AAVMF_CODE.fd</loader>
  	<nvram template='/usr/share/AAVMF/AAVMF_VARS.fd'>/var/lib/libvirt/qemu/nvram/yogurt_VARS.fd</nvram>`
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
		DriversISOPath:   filepath.Join(dataDir, "drivers", "virtio-win.iso"),
		GraphicsType:     graphicsType,
	})
	os.WriteFile(filepath.Join(dataDir, c.Name+".xml"), []byte(x), 0644) // for debugging
	return x
}

func createDisk(path string, sizeGiB uint) error {
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		return err
	}
	// qemu-img must be installed on the host (it's part of qemu-utils i think)
	cmd := exec.Command("qemu-img", "create", "-f", "qcow2", path, fmt.Sprintf("%dG", sizeGiB))
	if out, err := cmd.CombinedOutput(); err != nil {
		return fmt.Errorf("qemu-img create disk: %s: %w", out, err)
	}
	return nil
}

func validateConfig(config *server.VMConfig) error {
	if err := vmspec.ValidateVMName(config.Name); err != nil {
		return err
	}
	if config.VCPUs < 1 || config.VCPUs > MAX_VCPU {
		return fmt.Errorf("invalid VM vcpus (should be between 1 and %d, inclusive)", MAX_VCPU)
	}
	if config.MemoryMiB < 128 || config.MemoryMiB > MAX_MEMORY_MiB {
		return fmt.Errorf("invalid VM memory (should be between 128 MiB and %d MiB)", MAX_MEMORY_MiB)
	}
	if err := vmspec.ValidateFileName(config.BootFile); err != nil {
		return fmt.Errorf("invalid VM boot file: %w", err)
	}
	if _, err := vmspec.ValidateGraphicsType(config.GraphicsType); err != nil {
		return err
	}
	if config.DiskGiB < 1 || config.DiskGiB > MAX_DISK_GiB {
		return fmt.Errorf("invalid VM disk size (should be between 1 GiB and %d GiB)", MAX_DISK_GiB)
	}
	return nil
}
