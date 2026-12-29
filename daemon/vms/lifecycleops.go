package vms

import (
	"fmt"
	"log/slog"
	"os"
	"path/filepath"

	"github.com/tiredkangaroo/mechanicaldinosaurs/daemon/vms/vmspec"
	"libvirt.org/go/libvirt"
)

func StartVM(name string) error {
	slog.Info("starting vm", "name", name)
	domain, conn, err := getDomain(name)
	if err != nil {
		return err
	}
	defer conn.Close()
	defer domain.Free()

	ensureBrowserDisplay(conn, domain, name)
	return domain.Create() // this should work i think
}

// ensureBrowserDisplay gives a stopped VM the VNC display the console's in-browser
// viewer needs, if it was created without one (a SPICE VM from an older daemon).
// Displays can't be added to a running VM. The VM works without it, so a failure
// is only logged.
func ensureBrowserDisplay(conn *libvirt.Connect, domain *libvirt.Domain, name string) {
	xmlDesc, err := domain.GetXMLDesc(libvirt.DOMAIN_XML_INACTIVE | libvirt.DOMAIN_XML_SECURE)
	if err != nil {
		slog.Error("add browser display: get domain XML", "name", name, "error", err)
		return
	}
	updated, changed, err := vmspec.WithBrowserDisplay(xmlDesc)
	if err != nil {
		slog.Error("add browser display", "name", name, "error", err)
		return
	}
	if !changed {
		return
	}
	defined, err := conn.DomainDefineXML(updated)
	if err != nil {
		slog.Error("add browser display: define domain", "name", name, "error", err)
		return
	}
	defined.Free()
	slog.Info("added a browser display to vm", "name", name)
}

func StopVM(name string, graceful bool) error {
	domain, conn, err := getDomain(name)
	if err != nil {
		return err
	}
	defer conn.Close()
	defer domain.Free()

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
	defer domain.Free()

	if graceful {
		slog.Info("rebooting vm gracefully", "name", name)
		return domain.Reboot(libvirt.DOMAIN_REBOOT_DEFAULT)
	}
	slog.Info("rebooting vm forcefully", "name", name)
	if err := domain.Destroy(); err != nil {
		return err
	}
	ensureBrowserDisplay(conn, domain, name)
	return domain.Create()
}

func UpdateVM(name string, vcpus uint, memoryMiB uint, storage uint64) error {
	domain, conn, err := getDomain(name)
	if err != nil {
		return err
	}
	defer conn.Close()
	defer domain.Free()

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
	defer domain.Free()

	slog.Info("deleting vm", "name", name)
	_ = domain.Destroy() // best-effort stop; ignore error if already off
	diskPath := filepath.Join(dataDir, "disks", name+".qcow2")
	if err := domain.UndefineFlags(libvirt.DOMAIN_UNDEFINE_NVRAM); err != nil {
		domain.Undefine() // try again without the NVRAM flag in case the domain doesn't have NVRAM defined
	}
	return os.Remove(diskPath) // kaboom kablow goes my disk
}

func GetVMStatus(name string) (string, error) {
	domain, conn, err := getDomain(name)
	if err != nil {
		return "", err
	}
	defer conn.Close()
	defer domain.Free()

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
//
// The caller has to free the domain as well as close the connection: libvirt keeps a
// connection open for as long as a domain from it isn't freed.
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
