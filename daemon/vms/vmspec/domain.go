package vmspec

import (
	"bytes"
	"encoding/xml"
	"fmt"
)

// DomainParams are the values interpolated into the libvirt domain XML.
//
// FirmwareXML and ExtraFeaturesXML are trusted, daemon-generated XML
// fragments and are inserted verbatim. Every other string is XML-escaped.
type DomainParams struct {
	Name             string
	MemoryMiB        uint
	VCPUs            uint
	Arch             string
	MachineType      string
	FirmwareXML      string
	ExtraFeaturesXML string
	DiskPath         string
	DiskDevPrefix    string
	DiskBus          string
	BootDiskDevice   string
	ISOPath          string
	DriversISOPath   string
	ExtraISOPath     string // optional
	GraphicsType     string
}

// Escape returns s escaped for use in XML character data or a quoted attribute value.
func Escape(s string) string {
	var b bytes.Buffer
	_ = xml.EscapeText(&b, []byte(s)) // escapes & < > ' " and control characters
	return b.String()
}

// DomainXML renders the libvirt domain definition for p.
func DomainXML(p DomainParams) string {
	e := Escape
	return fmt.Sprintf(domainXMLTemplate,
		e(p.Name),
		p.MemoryMiB,
		p.MemoryMiB,
		p.VCPUs,
		e(p.Arch),
		e(p.MachineType),
		p.FirmwareXML,
		p.ExtraFeaturesXML,
		e(p.DiskPath),
		e(p.DiskDevPrefix),
		e(p.DiskBus),
		e(p.BootDiskDevice),
		e(p.ISOPath),
		e(p.DiskDevPrefix),
		e(p.DiskBus),
		e(p.DriversISOPath),
		extraISOXML(p.ExtraISOPath),
		e(p.GraphicsType),
		extraGraphicsXML(p.GraphicsType),
	)
}

func extraISOXML(path string) string {
	if path == "" {
		return ""
	}
	return fmt.Sprintf(`<disk type='file' device='cdrom'>
  		<driver name='qemu' type='raw'/>
  		<source file='%s'/>
  		<target dev='sdd' bus='sata'/>
  		<readonly/>
	</disk>`, Escape(path))
}

const domainXMLTemplate = `
<domain type='kvm'>
  <name>%s</name>
  <memory unit='MiB'>%d</memory>
  <currentMemory unit='MiB'>%d</currentMemory>
  <vcpu placement='static'>%d</vcpu>

  <os>
    <type arch='%s' machine='%s'>hvm</type>
	%s
    <bootmenu enable='yes'/>
  </os>

  <features>
    <acpi/>  <!-- lets the guest OS respond to shutdown signals -->
	%s
  </features>

  <cpu mode='host-passthrough'/>  <!-- best performance; guest sees real CPU -->

  <clock offset='utc'>
    <timer name='rtc' tickpolicy='catchup'/>
    <timer name='pit' tickpolicy='delay'/>
    <timer name='hpet' present='no'/>
  </clock>

  <on_poweroff>destroy</on_poweroff>
  <on_reboot>restart</on_reboot>
  <on_crash>destroy</on_crash>

  <devices>
	<controller type='usb' index='0' model='qemu-xhci'>
    </controller>
	<input type='keyboard' bus='usb'/>
	<input type='mouse' bus='usb'/>

    <!-- Primary disk (persistent, writable) -->
    <disk type='file' device='disk'>
      <driver name='qemu' type='qcow2' cache='writeback'/>
      <source file='%s'/>
      <target dev='%sa' bus='%s'/>
	  <boot order='1'/>
    </disk>

    <!-- Boot ISO -->
    <disk type='file' device='%s'>
      <driver name='qemu' type='raw'/>
      <source file='%s'/>
      <target dev='%sb' bus='%s'/>
      <readonly/>
	  <boot order='2'/>
    </disk>

	<!-- Virtio Windows Drivers -->
	<disk type='file' device='cdrom'>
  		<driver name='qemu' type='raw'/>
  		<source file='%s'/>
  		<target dev='sdc' bus='sata'/>
  		<readonly/>
	</disk>
	%s

    <!-- Networking via NAT bridge -->
    <interface type='network'>
      <source network='default'/>
      <model type='virtio'/>
    </interface>

    <graphics type='%s' autoport='yes'>
      <listen type='address' address='127.0.0.1'/>
	  <image compression='off'/>
    </graphics>
    %s
	<sound model='ich9'/>
    <video>
      <model type='virtio' vram='16384'/>  <!-- vga is broadly compatible -->
    </video>

    <!-- tablet input fixes mouse cursor alignment in VNC -->
    <input type='tablet' bus='usb'/>

    <!-- guest agent channel for graceful shutdown -->
    <channel type='unix'>
      <target type='virtio' name='org.qemu.guest_agent.0'/>
    </channel>

    <memballoon model='virtio'/>  <!-- allows runtime memory adjustment -->
  </devices>
</domain>`
