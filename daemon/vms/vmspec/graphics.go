package vmspec

import (
	"encoding/xml"
	"fmt"
	"strings"
)

// browserDisplayXML is the display the console's in-browser viewer connects to.
// Browsers can only speak VNC, so SPICE VMs get this one next to their own. Like
// every VM display it only listens on localhost; the daemon proxies it.
const browserDisplayXML = `<graphics type='vnc' autoport='yes'>
      <listen type='address' address='127.0.0.1'/>
    </graphics>
  `

// extraGraphicsXML returns the graphics a VM needs besides its own type.
func extraGraphicsXML(graphicsType string) string {
	if graphicsType == "spice" {
		return browserDisplayXML
	}
	return ""
}

type graphicsDevice struct {
	Type string `xml:"type,attr"`
	Port int    `xml:"port,attr"` // -1 while the VM is off
}

func graphicsDevices(domainXML string) ([]graphicsDevice, error) {
	var d struct {
		Graphics []graphicsDevice `xml:"devices>graphics"`
	}
	if err := xml.Unmarshal([]byte(domainXML), &d); err != nil {
		return nil, fmt.Errorf("parse domain XML: %w", err)
	}
	return d.Graphics, nil
}

// PrimaryGraphicsType is the graphics type the VM was created with ("" if none).
// A VM with both has SPICE as its own and VNC for the browser.
func PrimaryGraphicsType(domainXML string) (string, error) {
	devices, err := graphicsDevices(domainXML)
	if err != nil {
		return "", err
	}
	for _, want := range []string{"spice", "vnc"} {
		for _, g := range devices {
			if g.Type == want {
				return want, nil
			}
		}
	}
	return "", nil
}

// GraphicsPort returns the localhost port of the VM's running display of the given type.
func GraphicsPort(domainXML, graphicsType string) (int, error) {
	devices, err := graphicsDevices(domainXML)
	if err != nil {
		return 0, err
	}
	for _, g := range devices {
		if g.Type == graphicsType && g.Port > 0 {
			return g.Port, nil
		}
	}
	return 0, fmt.Errorf("no running %s display found", graphicsType)
}

// WithBrowserDisplay adds a VNC display to a domain definition that has none.
// It reports whether the definition changed.
func WithBrowserDisplay(domainXML string) (string, bool, error) {
	devices, err := graphicsDevices(domainXML)
	if err != nil {
		return "", false, err
	}
	for _, g := range devices {
		if g.Type == "vnc" {
			return domainXML, false, nil
		}
	}
	end := strings.LastIndex(domainXML, "</devices>")
	if end < 0 {
		return "", false, fmt.Errorf("domain XML has no devices")
	}
	return domainXML[:end] + browserDisplayXML + domainXML[end:], true, nil
}
