package vmspec

import (
	"encoding/xml"
	"errors"
	"fmt"
	"io"
	"strings"
)

// DomainChanges are the parts of a stopped VM's definition to change. Zero values
// are left as they are.
type DomainChanges struct {
	VCPUs        uint
	MemoryMiB    uint
	ISOPath      string // what the VM boots from after its disk
	GraphicsType string // "spice" or "vnc"
}

const spiceDisplayXML = `<graphics type='spice' autoport='yes'>
      <listen type='address' address='127.0.0.1'/>
      <image compression='off'/>
    </graphics>
  `

// WithChanges returns the domain definition with changes made to it. Everything else in
// it, such as the VM's UUID, MAC address and firmware settings, is kept as it is.
func WithChanges(domainXML string, changes DomainChanges) (string, error) {
	current, err := PrimaryGraphicsType(domainXML)
	if err != nil {
		return "", err
	}
	newGraphics := changes.GraphicsType != "" && changes.GraphicsType != current

	var vcpu, memory, bootISO bool
	edited, err := replaceElements(domainXML, func(path, element string) (string, bool, error) {
		switch path {
		case "domain/vcpu":
			vcpu = true
			if changes.VCPUs > 0 {
				return fmt.Sprintf("<vcpu placement='static'>%d</vcpu>", changes.VCPUs), true, nil
			}
		case "domain/memory", "domain/currentMemory":
			memory = true
			if changes.MemoryMiB > 0 {
				name := strings.TrimPrefix(path, "domain/")
				return fmt.Sprintf("<%s unit='MiB'>%d</%s>", name, changes.MemoryMiB, name), true, nil
			}
		case "domain/devices/disk":
			if changes.ISOPath == "" {
				return "", false, nil
			}
			var disk struct {
				Driver struct {
					Type string `xml:"type,attr"`
				} `xml:"driver"`
				Boot struct {
					Order int `xml:"order,attr"`
				} `xml:"boot"`
			}
			if err := xml.Unmarshal([]byte(element), &disk); err != nil {
				return "", false, err
			}
			if disk.Driver.Type != "raw" || disk.Boot.Order != 2 {
				return "", false, nil
			}
			edited, err := replaceElements(element, func(path, _ string) (string, bool, error) {
				if path != "disk/source" {
					return "", false, nil
				}
				bootISO = true
				return fmt.Sprintf("<source file='%s'/>", Escape(changes.ISOPath)), true, nil
			})
			return edited, true, err
		case "domain/devices/graphics":
			var display graphicsDevice
			if err := xml.Unmarshal([]byte(element), &display); err != nil {
				return "", false, err
			}
			// the VNC display stays either way: a SPICE VM has one for browsers
			return "", newGraphics && display.Type == "spice", nil
		case "domain/devices/audio":
			// libvirt made this to match the display, and makes a new one if it is missing
			return "", newGraphics, nil
		}
		return "", false, nil
	})
	if err != nil {
		return "", fmt.Errorf("edit domain XML: %w", err)
	}
	switch {
	case changes.VCPUs > 0 && !vcpu:
		return "", errors.New("domain XML has no vcpu")
	case changes.MemoryMiB > 0 && !memory:
		return "", errors.New("domain XML has no memory")
	case changes.ISOPath != "" && !bootISO:
		return "", errors.New("domain XML has no boot ISO")
	}
	if !newGraphics {
		return edited, nil
	}
	if changes.GraphicsType == "spice" {
		end := strings.LastIndex(edited, "</devices>")
		if end < 0 {
			return "", errors.New("domain XML has no devices")
		}
		edited = edited[:end] + spiceDisplayXML + edited[end:]
	}
	edited, _, err = WithBrowserDisplay(edited)
	return edited, err
}

// replaceElements calls replace with the path (such as "domain/devices/disk") and the text
// of each element, and puts what it returns in the element's place if it returns true. An
// element is visited after the ones inside it, and only one of the two can be replaced.
func replaceElements(doc string, replace func(path, element string) (string, bool, error)) (string, error) {
	type open struct {
		path  string
		start int64
	}
	var out strings.Builder
	var stack []open
	copied := int64(0)
	decoder := xml.NewDecoder(strings.NewReader(doc))
	for {
		start := decoder.InputOffset()
		token, err := decoder.RawToken()
		if err == io.EOF {
			break
		}
		if err != nil {
			return "", err
		}
		switch t := token.(type) {
		case xml.StartElement:
			path := t.Name.Local
			if t.Name.Space != "" {
				path = t.Name.Space + ":" + path
			}
			if len(stack) > 0 {
				path = stack[len(stack)-1].path + "/" + path
			}
			stack = append(stack, open{path, start})
		case xml.EndElement:
			if len(stack) == 0 {
				return "", errors.New("unexpected end of an element")
			}
			element := stack[len(stack)-1]
			stack = stack[:len(stack)-1]
			end := decoder.InputOffset()
			text, replaced, err := replace(element.path, doc[element.start:end])
			if err != nil {
				return "", err
			}
			if !replaced {
				continue
			}
			if element.start < copied {
				return "", fmt.Errorf("%s has a part that was already replaced", element.path)
			}
			out.WriteString(doc[copied:element.start])
			out.WriteString(text)
			copied = end
		}
	}
	if len(stack) > 0 {
		return "", errors.New("the document ends too early")
	}
	out.WriteString(doc[copied:])
	return out.String(), nil
}
