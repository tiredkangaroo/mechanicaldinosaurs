package vms

import (
	"fmt"
	"log/slog"
	"path/filepath"

	"github.com/tiredkangaroo/mechanicaldinosaurs/daemon/vms/vmspec"
	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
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

// UpdateVM changes the configuration of a stopped VM. It changes all that was asked for
// or nothing.
func UpdateVM(req server.UpdateVMReq) error {
	domain, conn, err := getDomain(req.Name)
	if err != nil {
		return err
	}
	defer conn.Close()
	defer domain.Free()

	state, _, err := domain.GetState()
	if err != nil {
		return fmt.Errorf("get domain state: %w", err)
	}
	if state != libvirt.DOMAIN_SHUTOFF {
		return server.ErrorResponse{Status: 409, Message: "stop the VM to change its configuration"}
	}
	xmlDesc, err := domain.GetXMLDesc(libvirt.DOMAIN_XML_INACTIVE | libvirt.DOMAIN_XML_SECURE)
	if err != nil {
		return fmt.Errorf("get domain XML description: %w", err)
	}
	current, _, err := GetConfigFromXML(xmlDesc)
	if err != nil {
		return err
	}

	changes, err := changesFor(req, current)
	if err != nil {
		return server.ErrorResponse{Status: 400, Message: err.Error()}
	}
	updated, err := vmspec.WithChanges(xmlDesc, changes)
	if err != nil {
		return err
	}
	slog.Info("updating vm", "name", req.Name, "changes", changes, "disk_gib", req.DiskGiB)
	defined, err := conn.DomainDefineXML(updated)
	if err != nil {
		return fmt.Errorf("define domain: %w", err)
	}
	defined.Free()

	// last, because a disk can't be made smaller again if something else fails
	if req.DiskGiB > current.DiskGiB {
		diskPath := filepath.Join(dataDir, "disks", req.Name+".qcow2")
		if err := qemuImg("resize", "-f", "qcow2", diskPath, fmt.Sprintf("%dG", req.DiskGiB)); err != nil {
			if previous, undoErr := conn.DomainDefineXML(xmlDesc); undoErr != nil {
				slog.Error("undo vm update", "name", req.Name, "error", undoErr)
			} else {
				previous.Free()
			}
			return err
		}
	}
	return nil
}

// changesFor checks an update and leaves out what is already so. A value the VM already
// has is always fine, even if a new VM could not have it: the boot media of a launched
// VM, for example, is not one of the boot files.
func changesFor(req server.UpdateVMReq, current server.VMConfig) (vmspec.DomainChanges, error) {
	var changes vmspec.DomainChanges
	if req.VCPUs != 0 && req.VCPUs != current.VCPUs {
		if err := validateVCPUs(req.VCPUs); err != nil {
			return changes, err
		}
		changes.VCPUs = req.VCPUs
	}
	if req.MemoryMiB != 0 && req.MemoryMiB != current.MemoryMiB {
		if err := validateMemory(req.MemoryMiB); err != nil {
			return changes, err
		}
		changes.MemoryMiB = req.MemoryMiB
	}
	if req.DiskGiB != 0 && req.DiskGiB != current.DiskGiB {
		if req.DiskGiB < current.DiskGiB {
			return changes, fmt.Errorf("the disk can't be made smaller than it is (%d GiB)", current.DiskGiB)
		}
		if err := validateDisk(req.DiskGiB); err != nil {
			return changes, err
		}
	}
	if req.GraphicsType != "" && req.GraphicsType != current.GraphicsType {
		if _, err := vmspec.ValidateGraphicsType(req.GraphicsType); err != nil {
			return changes, err
		}
		changes.GraphicsType = req.GraphicsType
	}
	if req.BootFile != "" && req.BootFile != current.BootFile {
		isoPath, err := bootFilePath(req.BootFile)
		if err != nil {
			return changes, err
		}
		changes.ISOPath = isoPath
	}
	return changes, nil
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
	// libvirt refuses to undefine a VM that has NVRAM or a saved state unless told to
	// remove those too
	if err := domain.UndefineFlags(libvirt.DOMAIN_UNDEFINE_NVRAM | libvirt.DOMAIN_UNDEFINE_MANAGED_SAVE); err != nil {
		// try again without the flags, in case this VM doesn't support them
		if domain.Undefine() != nil {
			return fmt.Errorf("undefine domain: %w", err) // still listed, so it keeps its disk
		}
	}
	return removeVMFiles(dataDir, name)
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
