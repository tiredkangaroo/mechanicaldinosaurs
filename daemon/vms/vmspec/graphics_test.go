package vmspec

import (
	"strings"
	"testing"
)

func TestBrowserDisplayIsAddedOnlyWhenMissing(t *testing.T) {
	vnc := DomainXML(params("vm1", "/data/boot_files/a.iso", "vnc"))
	if n := elementPaths(t, vnc)["domain/devices/graphics"]; n != 1 {
		t.Errorf("a vnc VM has %d displays, want 1", n)
	}
	if _, changed, err := WithBrowserDisplay(vnc); err != nil || changed {
		t.Errorf("WithBrowserDisplay(vnc) changed = %v, %v", changed, err)
	}

	spice := DomainXML(params("vm1", "/data/boot_files/a.iso", "spice"))
	if n := elementPaths(t, spice)["domain/devices/graphics"]; n != 2 {
		t.Errorf("a new spice VM has %d displays, want 2", n)
	}
	if got, _ := PrimaryGraphicsType(spice); got != "spice" {
		t.Errorf("PrimaryGraphicsType = %q, want spice", got)
	}

	old := `<domain><name>x</name><devices><graphics type='spice' port='-1'/></devices></domain>`
	upgraded, changed, err := WithBrowserDisplay(old)
	if err != nil || !changed {
		t.Fatalf("WithBrowserDisplay(old spice) changed = %v, %v", changed, err)
	}
	if n := elementPaths(t, upgraded)["domain/devices/graphics"]; n != 2 {
		t.Errorf("upgraded VM has %d displays, want 2", n)
	}
	if _, _, err := WithBrowserDisplay(`<domain><name>x</name></domain>`); err == nil {
		t.Error("a definition without devices should be refused")
	}
}

func TestGraphicsPort(t *testing.T) {
	running := `<domain><devices><graphics type='spice' port='5900'/><graphics type='vnc' port='5901'/></devices></domain>`
	for kind, want := range map[string]int{"spice": 5900, "vnc": 5901} {
		if got, err := GraphicsPort(running, kind); err != nil || got != want {
			t.Errorf("GraphicsPort(%s) = %d, %v; want %d", kind, got, err, want)
		}
	}
	if _, err := GraphicsPort(`<domain><devices><graphics type='vnc' port='-1'/></devices></domain>`, "vnc"); err == nil {
		t.Error("a VM that is off has no port")
	}
}

func TestNetworkHostAddress(t *testing.T) {
	doc := `<network><name>default</name><forward mode='nat'/><bridge name='virbr0'/>
  <ip family='ipv6' address='fd00::1' prefix='64'/>
  <ip address='192.168.122.1' netmask='255.255.255.0'><dhcp><range start='192.168.122.2' end='192.168.122.254'/></dhcp></ip></network>`
	if got, err := NetworkHostAddress(doc); err != nil || got != "192.168.122.1" {
		t.Errorf("NetworkHostAddress = %q, %v", got, err)
	}
	if _, err := NetworkHostAddress(`<network><name>isolated</name></network>`); err == nil {
		t.Error("a network without an address should be an error")
	}
}

func TestExtraISO(t *testing.T) {
	if xml := DomainXML(DomainParams{}); strings.Contains(xml, "dev='sdd'") {
		t.Error("there is an extra CD without an extra ISO")
	}
	if xml := DomainXML(DomainParams{ExtraISOPath: "/a'b.iso"}); !strings.Contains(xml, "<source file='/a&#39;b.iso'/>") {
		t.Errorf("the extra ISO is missing or not escaped: %s", xml)
	}
}
