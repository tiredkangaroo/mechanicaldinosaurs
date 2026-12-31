package vmspec

import (
	"strings"
	"testing"
)

// what libvirt makes of a definition, with parts the daemon doesn't write itself
const storedDomain = `<domain type='kvm' xmlns:qemu='http://libvirt.org/schemas/domain/qemu/1.0'>
  <name>vm1</name>
  <uuid>8a1f1c4e-0000-4000-8000-000000000001</uuid>
  <memory unit='KiB'>1048576</memory>
  <currentMemory unit='KiB'>1048576</currentMemory>
  <vcpu placement='static'>1</vcpu>
  <os><nvram template='/usr/share/VARS.fd'>/var/lib/nvram/vm1.fd</nvram></os>
  <devices>
    <disk type='file' device='disk'>
      <driver name='qemu' type='qcow2'/>
      <source file='/data/disks/vm1.qcow2'/>
      <boot order='1'/>
    </disk>
    <disk type='file' device='cdrom'>
      <driver name='qemu' type='raw'/>
      <source file='/data/boot_files/old.iso'/>
      <readonly/>
      <boot order='2'/>
    </disk>
    <disk type='file' device='cdrom'>
      <driver name='qemu' type='raw'/>
      <source file='/data/drivers/virtio-win.iso'/>
    </disk>
    <interface type='network'><mac address='52:54:00:11:22:33'/></interface>
    <graphics type='spice' autoport='yes'><listen type='address' address='127.0.0.1'/></graphics>
    <graphics type='vnc' port='-1' autoport='yes'><listen type='address' address='127.0.0.1'/></graphics>
    <sound model='ich9'/>
    <audio id='1' type='spice'/>
    <memballoon model='virtio'/>
  </devices>
  <qemu:commandline><qemu:arg value='-foo'/></qemu:commandline>
</domain>`

func TestWithChangesKeepsTheRest(t *testing.T) {
	if got, err := WithChanges(storedDomain, DomainChanges{}); err != nil || got != storedDomain {
		t.Errorf("no changes gave %v and\n%s", err, got)
	}
	got, err := WithChanges(storedDomain, DomainChanges{VCPUs: 4, MemoryMiB: 2048, ISOPath: "/data/boot_files/a&b.iso", GraphicsType: "spice"})
	if err != nil {
		t.Fatal(err)
	}
	want := strings.NewReplacer(
		"<memory unit='KiB'>1048576<", "<memory unit='MiB'>2048<",
		"<currentMemory unit='KiB'>1048576<", "<currentMemory unit='MiB'>2048<",
		"'static'>1<", "'static'>4<",
		"/data/boot_files/old.iso", "/data/boot_files/a&amp;b.iso",
	).Replace(storedDomain)
	if got != want {
		t.Errorf("got\n%s\nwant\n%s", got, want)
	}
}

func TestWithChangesSwitchesDisplays(t *testing.T) {
	stored, _, _ := strings.Cut(storedDomain, "<qemu:commandline>") // elementPaths refuses it
	stored += "</domain>"
	vnc, err := WithChanges(stored, DomainChanges{GraphicsType: "vnc"})
	if err != nil {
		t.Fatal(err)
	}
	if got, _ := PrimaryGraphicsType(vnc); got != "vnc" {
		t.Errorf("graphics type = %q, want vnc", got)
	}
	paths := elementPaths(t, vnc)
	if paths["domain/devices/graphics"] != 1 || paths["domain/devices/audio"] != 0 || paths["domain/devices/sound"] != 1 {
		t.Errorf("a VM changed to vnc has %v", paths)
	}

	spice, err := WithChanges(vnc, DomainChanges{GraphicsType: "spice"})
	if err != nil {
		t.Fatal(err)
	}
	if got, _ := PrimaryGraphicsType(spice); got != "spice" {
		t.Errorf("graphics type = %q, want spice", got)
	}
	if n := elementPaths(t, spice)["domain/devices/graphics"]; n != 2 {
		t.Errorf("a VM changed to spice has %d displays, want 2", n)
	}

	// SPICE VMs of older daemons have no VNC display to fall back to
	old := `<domain><name>x</name><devices><graphics type='spice'/></devices></domain>`
	vnc, err = WithChanges(old, DomainChanges{GraphicsType: "vnc"})
	if err != nil {
		t.Fatal(err)
	}
	if got, _ := PrimaryGraphicsType(vnc); got != "vnc" {
		t.Errorf("graphics type = %q, want vnc", got)
	}
}

func TestWithChangesWorksOnNewDefinitions(t *testing.T) {
	doc := DomainXML(params("vm1", "/data/boot_files/a.iso", "vnc"))
	got, err := WithChanges(doc, DomainChanges{VCPUs: 3, MemoryMiB: 512, ISOPath: "/data/boot_files/b.iso", GraphicsType: "spice"})
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(got, "a.iso") || strings.Count(got, "b.iso") != 1 {
		t.Errorf("the boot ISO wasn't changed once:\n%s", got)
	}
}

func TestWithChangesRefusesWhatItCannotChange(t *testing.T) {
	empty := `<domain><name>x</name><devices></devices></domain>`
	for _, changes := range []DomainChanges{{VCPUs: 1}, {MemoryMiB: 512}, {ISOPath: "/a.iso"}} {
		if _, err := WithChanges(empty, changes); err == nil {
			t.Errorf("WithChanges(%+v) should fail on a VM without it", changes)
		}
	}
	for _, doc := range []string{"", "<domain>", "not xml"} {
		if _, err := WithChanges(doc, DomainChanges{VCPUs: 1}); err == nil {
			t.Errorf("WithChanges(%q) should fail", doc)
		}
	}
}
