package vms

import (
	"encoding/xml"
	"strings"
	"testing"
)

// The arm64 firmware XML must not pin an NVRAM path: libvirt then gives each
// domain its own <name>_VARS.fd instead of every VM sharing one file.
func TestArm64FirmwareXMLUsesPerDomainNVRAM(t *testing.T) {
	var osElem struct {
		Loader struct {
			Type string `xml:"type,attr"`
			Path string `xml:",chardata"`
		} `xml:"loader"`
		NVRAM *struct {
			Template string `xml:"template,attr"`
			Path     string `xml:",chardata"`
		} `xml:"nvram"`
	}
	if err := xml.Unmarshal([]byte("<os>"+arm64FirmwareXML+"</os>"), &osElem); err != nil {
		t.Fatalf("firmware XML does not parse: %v", err)
	}
	if osElem.Loader.Type != "pflash" || osElem.Loader.Path == "" {
		t.Errorf("unexpected loader: %+v", osElem.Loader)
	}
	if osElem.NVRAM == nil {
		t.Fatal("missing <nvram> element")
	}
	if osElem.NVRAM.Template == "" {
		t.Error("<nvram> has no template")
	}
	if p := strings.TrimSpace(osElem.NVRAM.Path); p != "" {
		t.Errorf("<nvram> pins a shared path %q; leave it empty so libvirt generates one per domain", p)
	}
}
