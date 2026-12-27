package netlog

import (
	"encoding/binary"
	"net/netip"
	"strings"
	"time"

	"golang.org/x/net/dns/dnsmessage"
)

const (
	nameLifetime = 6 * time.Hour // how long a name is remembered after its last DNS reply
	maxNames     = 50000
)

type nameKey struct {
	cgroup uint64 // 0 for every process
	ip     netip.Addr
}

type knownName struct {
	name string
	seen time.Time
}

// nameCache remembers which name each process looked up to get an IP address. Many sites
// share addresses, so what the same service or container looked up comes first.
type nameCache map[nameKey]knownName

func (c nameCache) add(cgroup uint64, name string, ips []netip.Addr, now time.Time) {
	if len(c) > maxNames {
		c.expire(now)
		if len(c) > maxNames {
			clear(c)
		}
	}
	for _, ip := range ips {
		c[nameKey{cgroup, ip}] = knownName{name, now}
		c[nameKey{0, ip}] = knownName{name, now}
	}
}

func (c nameCache) lookup(cgroup uint64, ip netip.Addr) string {
	if known, ok := c[nameKey{cgroup, ip}]; ok {
		return known.name
	}
	return c[nameKey{0, ip}].name
}

func (c nameCache) expire(now time.Time) {
	for key, known := range c {
		if now.Sub(known.seen) > nameLifetime {
			delete(c, key)
		}
	}
}

// transportPayload returns what a TCP or UDP packet carries, given the whole IP packet.
func transportPayload(packet []byte) []byte {
	if len(packet) < 20 {
		return nil
	}
	header, protocol := int(packet[0]&0x0f)*4, packet[9]
	if packet[0]>>4 == 6 {
		header, protocol = 40, packet[6]
	}
	switch protocol {
	case protocolUDP:
		header += 8
	case protocolTCP:
		if len(packet) < header+13 {
			return nil
		}
		header += int(packet[header+12]>>4) * 4
	default:
		return nil
	}
	if len(packet) < header {
		return nil
	}
	return packet[header:]
}

// parseDNSReply returns the name that was asked for and the addresses it has.
func parseDNSReply(data []byte) (string, []netip.Addr) {
	var p dnsmessage.Parser
	header, err := p.Start(data)
	if err != nil || !header.Response {
		return "", nil
	}
	question, err := p.Question()
	if err != nil || p.SkipAllQuestions() != nil {
		return "", nil
	}
	var ips []netip.Addr
	for {
		answer, err := p.AnswerHeader()
		if err != nil {
			break // the end, or a reply that was cut off
		}
		switch answer.Type {
		case dnsmessage.TypeA:
			r, err := p.AResource()
			if err != nil {
				return "", nil
			}
			ips = append(ips, netip.AddrFrom4(r.A))
		case dnsmessage.TypeAAAA:
			r, err := p.AAAAResource()
			if err != nil {
				return "", nil
			}
			ips = append(ips, netip.AddrFrom16(r.AAAA).Unmap())
		default:
			if p.SkipAnswer() != nil {
				return "", nil
			}
		}
	}
	return cleanName(question.Name.String()), ips
}

// parseServerName returns the server name in a TLS ClientHello, which is sent unencrypted
// when a connection starts. The end of the message may be missing.
func parseServerName(data []byte) string {
	r := reader(data)
	r.skip(5 + 4 + 2 + 32)  // record header, handshake header, version, random
	r.skip(int(r.uint8()))  // session ID
	r.skip(int(r.uint16())) // cipher suites
	r.skip(int(r.uint8()))  // compression methods
	r.uint16()              // length of the extensions
	for len(r) >= 4 {
		kind, size := r.uint16(), int(r.uint16())
		if kind != 0 { // server_name
			r.skip(size)
			continue
		}
		r.uint16() // length of the list
		if r.uint8() != 0 {
			return ""
		}
		n := int(r.uint16())
		if n > len(r) {
			return ""
		}
		return cleanName(string(r[:n]))
	}
	return ""
}

// reader takes bytes off the front of a message. Past the end, it reads zeros.
type reader []byte

func (r *reader) skip(n int) { *r = (*r)[min(n, len(*r)):] }

func (r *reader) uint8() uint8 {
	if len(*r) < 1 {
		return 0
	}
	v := (*r)[0]
	r.skip(1)
	return v
}

func (r *reader) uint16() uint16 {
	if len(*r) < 2 {
		*r = nil
		return 0
	}
	v := binary.BigEndian.Uint16(*r)
	r.skip(2)
	return v
}

// cleanName returns name in lower case without the final dot, or nothing if it isn't
// a plausible host name: it comes from the network and ends up in a database and a page.
func cleanName(name string) string {
	name = strings.ToLower(strings.TrimSuffix(name, "."))
	if name == "" || len(name) > 253 {
		return ""
	}
	for _, c := range name {
		if (c < 'a' || c > 'z') && (c < '0' || c > '9') && c != '-' && c != '.' && c != '_' {
			return ""
		}
	}
	return name
}
