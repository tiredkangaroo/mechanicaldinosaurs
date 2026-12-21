package vms

import (
	"fmt"
	"log/slog"
	"os"
	"path/filepath"

	"libvirt.org/go/libvirt"
)

func StartVM(name string) error {
	slog.Info("starting vm", "name", name)
	domain, conn, err := getDomain(name)
	if err != nil {
		return err
	}
	defer conn.Close()

	return domain.Create() // this should work i think
}

func StopVM(name string, graceful bool) error {
	domain, conn, err := getDomain(name)
	if err != nil {
		return err
	}
	defer conn.Close()

	if graceful {
		slog.Info("shutting down vm gracefully", "name", name)
		return domain.Shutdown() // sends ACPI signal; guest OS shuts down cleanly
	}
	slog.Info("shutting down vm forcefully", "name", name)
	return domain.Destroy() // hard power-off
}

func RestartVM(name string, graceful bool) error {
	domain, conn, err := getDomain(name)
	if err != nil {
		return err
	}
	defer conn.Close()

	if graceful {
		slog.Info("rebooting vm gracefully", "name", name)
		return domain.Reboot(libvirt.DOMAIN_REBOOT_DEFAULT)
	}
	slog.Info("rebooting vm forcefully", "name", name)
	if err := domain.Destroy(); err != nil {
		return err
	}
	return domain.Create()
}

func UpdateVM(name string, vcpus uint, memoryMiB uint, storage uint64) error {
	domain, conn, err := getDomain(name)
	if err != nil {
		return err
	}
	defer conn.Close()

	if memoryMiB > 0 {
		// memory can be changed live but vCPUs usually require a reboot unless the guest supports hotplug
		if err := domain.SetMemory(uint64(memoryMiB) * 1024); err != nil {
			return fmt.Errorf("set memory: %w", err)
		}
	}
	if vcpus > 0 {
		if err := domain.SetVcpus(vcpus); err != nil {
			return fmt.Errorf("set vcpus: %w", err)
		}
	}
	if storage > 0 {
		return fmt.Errorf("updating storage is not supported")
	}
	return nil
}

func DeleteVM(name string) error {
	domain, conn, err := getDomain(name)
	if err != nil {
		return err
	}
	defer conn.Close()

	slog.Info("deleting vm", "name", name)
	_ = domain.Destroy() // best-effort stop; ignore error if already off
	diskPath := filepath.Join(dataDir, "disks", name+".qcow2")
	if err := undefineDomain(domain); err != nil {
		return fmt.Errorf("undefine domain: %w", err)
	}
	return os.Remove(diskPath) // kaboom kablow goes my disk
}

// undefineDomain undefines domain and deletes its NVRAM file, if it has one.
func undefineDomain(domain *libvirt.Domain) error {
	if err := domain.UndefineFlags(libvirt.DOMAIN_UNDEFINE_NVRAM); err != nil {
		return domain.Undefine() // try again without the NVRAM flag in case the domain doesn't have NVRAM defined
	}
	return nil
}

func GetVMStatus(name string) (string, error) {
	domain, conn, err := getDomain(name)
	if err != nil {
		return "", err
	}
	defer conn.Close()

	state, _, err := domain.GetState()
	if err != nil {
		return "", err
	}
	switch state {
	case libvirt.DOMAIN_RUNNING:
		return "running", nil
	case libvirt.DOMAIN_PAUSED:
		return "paused", nil
	case libvirt.DOMAIN_SHUTOFF:
		return "stopped", nil
	default:
		return "unknown", nil
	}
}

// we could probably just have a global libvert conn or a struct that holds it
func getDomain(name string) (*libvirt.Domain, *libvirt.Connect, error) {
	conn, err := libvirt.NewConnect("qemu:///system")
	if err != nil {
		return nil, nil, fmt.Errorf("connect: %w", err)
	}
	domain, err := conn.LookupDomainByName(name)
	if err != nil {
		conn.Close()
		return nil, nil, fmt.Errorf("domain not found: %w", err)
	}
	return domain, conn, nil
}
