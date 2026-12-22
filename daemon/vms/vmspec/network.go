package vmspec

import (
	"encoding/xml"
	"fmt"
	"net/netip"
)

// NetworkHostAddress returns the host's IPv4 address on a libvirt network.
func NetworkHostAddress(networkXML string) (string, error) {
	var n struct {
		IPs []struct {
			Address string `xml:"address,attr"`
		} `xml:"ip"`
	}
	if err := xml.Unmarshal([]byte(networkXML), &n); err != nil {
		return "", fmt.Errorf("parse network XML: %w", err)
	}
	for _, ip := range n.IPs {
		if addr, err := netip.ParseAddr(ip.Address); err == nil && addr.Is4() {
			return addr.String(), nil
		}
	}
	return "", fmt.Errorf("the VM network has no IPv4 address on this machine")
}
