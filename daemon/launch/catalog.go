package launch

import (
	"fmt"
	"strings"
	"time"
)

// System is an operating system that can be launched without going through setup.
//
// Linux systems start from the distribution's official cloud image, which sets itself
// up on its first boot. Windows has no such image, so it is installed once from
// Microsoft's evaluation ISO, unattended, and new VMs start from a copy of the result.
// The same is done for Linux with a desktop, so only the first launch has to wait.
type System struct {
	ID     string
	Name   string
	Family string            // "linux" or "windows"
	Source map[string]Source // by Go architecture
}

// Source is where a system comes from: a cloud image or an installation ISO.
type Source struct {
	URL string
	// Checksums is a file from the publisher with the SHA-256 or SHA-512 of the
	// download. Microsoft doesn't publish one; its files are only checked by HTTPS.
	Checksums string
	// WindowsIndex is the edition to install, by its number in the ISO.
	WindowsIndex int
}

const (
	linux   = "linux"
	windows = "windows"
)

// Images are remade once they are this old, so that new VMs aren't years of updates
// behind. For Windows it also matters that the evaluation period (90 days for
// Windows 11, 180 for Windows Server) starts when the image is made.
const (
	linuxImageLifetime   = 60 * 24 * time.Hour
	windowsImageLifetime = 45 * 24 * time.Hour
)

func ubuntu(version string) map[string]Source {
	base := "https://cloud-images.ubuntu.com/releases/" + version + "/release/"
	sources := map[string]Source{}
	for _, arch := range []string{"amd64", "arm64"} {
		sources[arch] = Source{URL: base + "ubuntu-" + version + "-server-cloudimg-" + arch + ".img", Checksums: base + "SHA256SUMS"}
	}
	return sources
}

// The "generic" images have the full kernel. "genericcloud" ones lack display drivers.
func debian(version, codename string) map[string]Source {
	base := "https://cloud.debian.org/images/cloud/" + codename + "/latest/"
	sources := map[string]Source{}
	for _, arch := range []string{"amd64", "arm64"} {
		sources[arch] = Source{URL: base + "debian-" + version + "-generic-" + arch + ".qcow2", Checksums: base + "SHA512SUMS"}
	}
	return sources
}

func fedora(version, compose string) map[string]Source {
	sources := map[string]Source{}
	for goArch, arch := range map[string]string{"amd64": "x86_64", "arm64": "aarch64"} {
		path := "/pub/fedora/linux/releases/" + version + "/Cloud/" + arch + "/images/"
		sources[goArch] = Source{
			URL: "https://download.fedoraproject.org" + path + "Fedora-Cloud-Base-Generic-" + version + "-" + compose + "." + arch + ".qcow2",
			// not from a mirror, which could change both files
			Checksums: "https://dl.fedoraproject.org" + path + "Fedora-Cloud-" + version + "-" + compose + "-" + arch + "-CHECKSUM",
		}
	}
	return sources
}

// Microsoft only offers evaluation ISOs with a fixed address for x86-64.
func evaluation(linkID string, index int) map[string]Source {
	return map[string]Source{"amd64": {
		URL:          "https://go.microsoft.com/fwlink/?linkid=" + linkID + "&clcid=0x409&culture=en-us&country=us",
		WindowsIndex: index,
	}}
}

// Systems is everything on offer, in the order the console shows it.
var Systems = []System{
	{ID: "ubuntu-26.04", Name: "Ubuntu 26.04 LTS", Family: linux, Source: ubuntu("26.04")},
	{ID: "ubuntu-24.04", Name: "Ubuntu 24.04 LTS", Family: linux, Source: ubuntu("24.04")},
	{ID: "debian-13", Name: "Debian 13", Family: linux, Source: debian("13", "trixie")},
	{ID: "debian-12", Name: "Debian 12", Family: linux, Source: debian("12", "bookworm")},
	{ID: "fedora-45", Name: "Fedora 45", Family: linux, Source: fedora("45", "1.4")},
	{ID: "windows-11", Name: "Windows 11 Enterprise (evaluation)", Family: windows, Source: evaluation("2334167", 1)},
	// index 2 is Standard with a desktop; 1 is Standard without one
	{ID: "windows-server-2025", Name: "Windows Server 2025 (evaluation)", Family: windows, Source: evaluation("2345730", 2)},
	{ID: "windows-server-2022", Name: "Windows Server 2022 (evaluation)", Family: windows, Source: evaluation("2195280", 2)},
}

// image is a system as VMs start from it: with or without a desktop.
type image struct {
	System
	source  Source
	desktop bool
}

func findImage(id, arch string, desktop bool) (image, error) {
	for _, system := range Systems {
		if system.ID != id {
			continue
		}
		source, ok := system.Source[arch]
		if !ok {
			return image{}, invalid("%s isn't available for this machine's architecture (%s)", system.Name, arch)
		}
		return image{System: system, source: source, desktop: desktop || system.Family == windows}, nil
	}
	return image{}, invalid("unknown operating system %q", id)
}

// key names the image in files and VM names.
func (i image) key() string {
	if i.Family == linux && i.desktop {
		return i.ID + "-desktop"
	}
	return i.ID
}

// installed reports whether the image is made by running a VM, rather than used as
// it was downloaded.
func (i image) installed() bool { return i.desktop }

func (i image) lifetime() time.Duration {
	if i.Family == windows {
		return windowsImageLifetime
	}
	return linuxImageLifetime
}

// size is what the VM gets if the request doesn't say.
func (i image) size() (vcpus, memoryMiB, diskGiB uint) {
	switch {
	case i.Family == windows:
		return 4, 8192, 80
	case i.desktop:
		return 2, 4096, 40
	}
	return 2, 2048, 40
}

// smallest is the least that is known to work.
func (i image) smallest() (memoryMiB, diskGiB uint) {
	switch {
	case i.Family == windows:
		return 4096, builderDiskGiB(i)
	case i.desktop:
		return 2048, builderDiskGiB(i)
	}
	return 1024, 10
}

// builderDiskGiB is the size of an installed image's disk. A VM's disk can't be
// smaller than its image's.
func builderDiskGiB(i image) uint {
	if i.Family == windows {
		return 50
	}
	return 20
}

// findChecksum reads both kinds of checksum files: "<hash> [*]<file>" and
// "SHA256 (<file>) = <hash>".
func findChecksum(list, file string) (string, error) {
	for line := range strings.Lines(list) {
		fields := strings.Fields(line)
		switch {
		case len(fields) == 2 && strings.TrimPrefix(fields[1], "*") == file:
			return strings.ToLower(fields[0]), nil
		case len(fields) == 4 && strings.HasPrefix(fields[0], "SHA") && fields[1] == "("+file+")":
			return strings.ToLower(fields[3]), nil
		}
	}
	return "", fmt.Errorf("the publisher's checksum list doesn't have %s", file)
}
