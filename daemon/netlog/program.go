package netlog

import (
	"encoding/binary"

	"github.com/cilium/ebpf"
	"github.com/cilium/ebpf/asm"
)

// The kernel runs these programs for every packet that a socket on this machine sends or
// receives, in every container too. They only count: a packet is always let through
// unchanged. They are written with an assembler so that building the daemon doesn't need
// a C compiler for eBPF, or a kernel with BTF (Raspberry Pi OS has none).
//
// In C, each would be:
//
//	int watch(struct __sk_buff *skb) {
//		struct flowKey key = {};               // addresses and ports, from the IP and TCP/UDP headers
//		key.cgroup = bpf_skb_cgroup_id(skb);   // which service or container the socket belongs to
//		if (egress && skb->sk->dst_port)       // Kubernetes redirects packets for its services to pods
//			key = {…skb->sk};                  // before this runs, but not the replies: use the original
//		struct flowValue *v = bpf_map_lookup_elem(&flows, &key);
//		if (v) { v->sent (or received) += skb->len; v->flags |= flags; }
//		else   { bpf_map_update_elem(&flows, &key, &(struct flowValue){…}, BPF_NOEXIST); }
//		if (/* a DNS reply, the start of a TLS connection, or an HTTP request from a tunnel */)
//			bpf_perf_event_output(skb, &packets, …, &event, sizeof(event)); // event + packet
//		return 1;                              // let it through
//	}

// flowKey is one connection as one of its sockets sees it. The layout is shared with the
// programs. IPv4 addresses are stored as IPv4-mapped IPv6 ones; ports are big-endian.
type flowKey struct {
	Cgroup     uint64
	Local      [16]byte
	Remote     [16]byte
	LocalPort  [2]byte
	RemotePort [2]byte
	Protocol   uint8
	_          [3]byte
}

func (k flowKey) localPort() uint16  { return binary.BigEndian.Uint16(k.LocalPort[:]) }
func (k flowKey) remotePort() uint16 { return binary.BigEndian.Uint16(k.RemotePort[:]) }

// flowValue is what was counted for a connection. Also shared with the programs.
type flowValue struct {
	Sent     uint64
	Received uint64
	Started  uint64 // CLOCK_MONOTONIC, in nanoseconds
	Flags    uint32
	_        uint32
}

// packetEvent comes before each packet that the programs hand over. The counts are those
// from before the packet; nothing else in Value is set.
type packetEvent struct {
	Value flowValue
	Key   flowKey
}

const (
	flagOpenedHere    = 1 << iota // this side sent the TCP SYN
	flagOpenedThere               // the other side did
	flagReceivedFirst             // the first packet seen was an incoming one
	flagClosed                    // a TCP FIN or RST was seen
)

const (
	flowKeySize   = 48
	flowValueSize = 32

	maxTunnels = 256 // control groups with a cloudflared

	maxFlows = 65536 // the least recently used ones make room for new ones

	protocolICMP   = 1
	protocolTCP    = 6
	protocolUDP    = 17
	protocolICMPv6 = 58

	// how much of a DNS reply, TLS ClientHello or HTTP request is looked at
	maxPacketBytes = 4096
)

// where things are on the programs' stack. The value and the key make up a packetEvent.
const (
	stackKey    = -flowKeySize
	stackValue  = stackKey - flowValueSize
	stackHeader = stackValue - 40 // the IP header
	stackL4     = stackHeader - 8 // ports, then TCP flags or the start of the payload

	keyLocal, keyRemote            = stackKey + 8, stackKey + 24
	keyLocalPort, keyRemotePort    = stackKey + 40, stackKey + 42
	keyProtocol                    = stackKey + 44
	valueSent, valueReceived       = 0, 8
	valueStarted, valueFlags       = 16, 24
	skbLen, skbSocket              = 0, 168 // offsets in struct __sk_buff
	sockLocalIP4, sockLocalIP6     = 24, 28 // offsets in struct bpf_sock
	sockLocalPort, sockRemotePort  = 44, 48
	sockRemoteIP4, sockRemoteIP6   = 52, 56
	tcpFIN, tcpSYN, tcpRST, tcpACK = 0x01, 0x02, 0x04, 0x10
)

// how HTTP requests start, as far as they are told apart
var httpMethods = []string{"GET ", "HEAD", "POST", "PUT ", "PATC", "DELE", "OPTI"}

// watchProgram assembles the program for packets that are sent (egress) or received.
// flows, packets and tunnels are the file descriptors of its maps.
func watchProgram(egress bool, flows, packets, tunnels int) asm.Instructions {
	source, destination := keyRemote, keyLocal
	sourcePort, destinationPort := keyRemotePort, keyLocalPort
	bytesAt, synFlag, firstFlags := valueReceived, int32(flagOpenedThere), int32(flagReceivedFirst)
	if egress {
		source, destination = keyLocal, keyRemote
		sourcePort, destinationPort = keyLocalPort, keyRemotePort
		bytesAt, synFlag, firstFlags = valueSent, flagOpenedHere, 0
	}

	// load copies size bytes of the packet to the stack, or ends the program
	// if the packet is shorter. The offset is already in R2.
	load := func(to int32, size int32, otherwise string) asm.Instructions {
		return asm.Instructions{
			asm.Mov.Reg(asm.R1, asm.R6),
			asm.Mov.Reg(asm.R3, asm.RFP),
			asm.Add.Imm(asm.R3, to),
			asm.Mov.Imm(asm.R4, size),
			asm.FnSkbLoadBytes.Call(),
			asm.JNE.Imm(asm.R0, 0, otherwise),
		}
	}
	copyStack := func(from, to, size int) (ins asm.Instructions) {
		for i := 0; i < size; i += 4 {
			ins = append(ins,
				asm.LoadMem(asm.R1, asm.RFP, int16(from+i), asm.Word),
				asm.StoreMem(asm.RFP, int16(to+i), asm.R1, asm.Word))
		}
		return ins
	}

	// R6: the packet, R7: flags for the flow, R8: where the TCP/UDP header is, R9: protocol
	ins := asm.Instructions{
		asm.Mov.Reg(asm.R6, asm.R1),
		asm.Mov.Imm(asm.R7, 0),
	}
	for at := stackValue; at < 0; at += 8 {
		ins = append(ins, asm.StoreMem(asm.RFP, int16(at), asm.R7, asm.DWord))
	}

	ins = append(ins, asm.Mov.Imm(asm.R2, 0))
	ins = append(ins, load(stackHeader, 20, "pass")...)
	ins = append(ins,
		asm.LoadMem(asm.R8, asm.RFP, stackHeader, asm.Byte),
		asm.Mov.Reg(asm.R1, asm.R8),
		asm.RSh.Imm(asm.R1, 4),
		asm.JEq.Imm(asm.R1, 6, "ipv6"),
		asm.JNE.Imm(asm.R1, 4, "pass"),

		// IPv4. Only the first fragment of a packet has ports.
		asm.LoadMem(asm.R1, asm.RFP, stackHeader+6, asm.Half),
		asm.HostTo(asm.BE, asm.R1, asm.Half),
		asm.And.Imm(asm.R1, 0x1fff),
		asm.JNE.Imm(asm.R1, 0, "pass"),
		asm.And.Imm(asm.R8, 0x0f),
		asm.LSh.Imm(asm.R8, 2),
		asm.LoadMem(asm.R9, asm.RFP, stackHeader+9, asm.Byte),
		asm.StoreImm(asm.RFP, int16(source+10), 0xffff, asm.Half),
		asm.StoreImm(asm.RFP, int16(destination+10), 0xffff, asm.Half),
	)
	ins = append(ins, copyStack(stackHeader+12, source+12, 4)...)
	ins = append(ins, copyStack(stackHeader+16, destination+12, 4)...)
	ins = append(ins, asm.Ja.Label("transport"))

	ins = append(ins, asm.Mov.Imm(asm.R2, 0).WithSymbol("ipv6"))
	ins = append(ins, load(stackHeader, 40, "pass")...)
	ins = append(ins,
		asm.Mov.Imm(asm.R8, 40),
		asm.LoadMem(asm.R9, asm.RFP, stackHeader+6, asm.Byte),
	)
	ins = append(ins, copyStack(stackHeader+8, source, 16)...)
	ins = append(ins, copyStack(stackHeader+24, destination, 16)...)

	ins = append(ins,
		asm.StoreMem(asm.RFP, keyProtocol, asm.R9, asm.Byte).WithSymbol("transport"),
		asm.JEq.Imm(asm.R9, protocolTCP, "ports"),
		asm.JEq.Imm(asm.R9, protocolUDP, "ports"),
		asm.Ja.Label("count"),
		asm.Mov.Reg(asm.R2, asm.R8).WithSymbol("ports"),
	)
	ins = append(ins, load(stackL4, 4, "pass")...)
	ins = append(ins,
		asm.LoadMem(asm.R1, asm.RFP, stackL4, asm.Half),
		asm.StoreMem(asm.RFP, int16(sourcePort), asm.R1, asm.Half),
		asm.LoadMem(asm.R1, asm.RFP, stackL4+2, asm.Half),
		asm.StoreMem(asm.RFP, int16(destinationPort), asm.R1, asm.Half),
	)
	if egress {
		copySocket := func(from, to, size int) (ins asm.Instructions) {
			for i := 0; i < size; i += 4 {
				ins = append(ins,
					asm.LoadMem(asm.R2, asm.R1, int16(from+i), asm.Word),
					asm.StoreMem(asm.RFP, int16(to+i), asm.R2, asm.Word))
			}
			return ins
		}
		ins = append(ins,
			asm.LoadMem(asm.R1, asm.R6, skbSocket, asm.DWord),
			asm.JEq.Imm(asm.R1, 0, "addressed"),
			asm.LoadMem(asm.R2, asm.R1, sockRemotePort, asm.Word),
			asm.JNE.Imm(asm.R2, 0, "connected"),
			// a listening TCP socket that accepts a connection: only the connection's own
			// socket has the addresses, so this one packet isn't counted
			asm.JEq.Imm(asm.R9, protocolTCP, "pass"),
			asm.Ja.Label("addressed"),

			asm.StoreMem(asm.RFP, keyRemotePort, asm.R2, asm.Half).WithSymbol("connected"),
			asm.LoadMem(asm.R2, asm.R1, sockLocalPort, asm.Word),
			asm.HostTo(asm.BE, asm.R2, asm.Half), // the only one that isn't big-endian
			asm.StoreMem(asm.RFP, keyLocalPort, asm.R2, asm.Half),
			asm.LoadMem(asm.R2, asm.RFP, stackHeader, asm.Byte),
			asm.RSh.Imm(asm.R2, 4),
			asm.JEq.Imm(asm.R2, 6, "connected over ipv6"),
		)
		ins = append(ins, copySocket(sockLocalIP4, keyLocal+12, 4)...)
		ins = append(ins, copySocket(sockRemoteIP4, keyRemote+12, 4)...)
		ins = append(ins, asm.Ja.Label("addressed"))
		over6 := append(copySocket(sockLocalIP6, keyLocal, 16), copySocket(sockRemoteIP6, keyRemote, 16)...)
		over6[0] = over6[0].WithSymbol("connected over ipv6")
		ins = append(ins, over6...)
	}
	ins = append(ins,
		asm.JNE.Imm(asm.R9, protocolTCP, "count").WithSymbol("addressed"),

		asm.Mov.Reg(asm.R2, asm.R8),
		asm.Add.Imm(asm.R2, 13),
	)
	ins = append(ins, load(stackL4, 1, "pass")...)
	ins = append(ins,
		asm.LoadMem(asm.R1, asm.RFP, stackL4, asm.Byte),
		asm.Mov.Reg(asm.R2, asm.R1),
		asm.And.Imm(asm.R2, tcpFIN|tcpRST),
		asm.JEq.Imm(asm.R2, 0, "not closing"),
		asm.Or.Imm(asm.R7, flagClosed),
		asm.And.Imm(asm.R1, tcpSYN|tcpACK).WithSymbol("not closing"),
		asm.JNE.Imm(asm.R1, tcpSYN, "count"),
		asm.Or.Imm(asm.R7, synFlag),

		asm.Mov.Reg(asm.R1, asm.R6).WithSymbol("count"),
		asm.FnSkbCgroupId.Call(),
		asm.StoreMem(asm.RFP, stackKey, asm.R0, asm.DWord),
		asm.LoadMapPtr(asm.R1, flows),
		asm.Mov.Reg(asm.R2, asm.RFP),
		asm.Add.Imm(asm.R2, stackKey),
		asm.FnMapLookupElem.Call(),
		asm.JEq.Imm(asm.R0, 0, "new flow"),
		asm.LoadMem(asm.R1, asm.R0, valueSent, asm.DWord),
		asm.StoreMem(asm.RFP, stackValue+valueSent, asm.R1, asm.DWord),
		asm.LoadMem(asm.R1, asm.R0, valueReceived, asm.DWord),
		asm.StoreMem(asm.RFP, stackValue+valueReceived, asm.R1, asm.DWord),
		asm.LoadMem(asm.R1, asm.R6, skbLen, asm.Word),
		asm.AddAtomic.Mem(asm.R0, asm.R1, asm.DWord, int16(bytesAt)),
		asm.JEq.Imm(asm.R7, 0, "look closer"),
		asm.LoadMem(asm.R1, asm.R0, valueFlags, asm.Word),
		asm.Or.Reg(asm.R1, asm.R7),
		asm.StoreMem(asm.R0, valueFlags, asm.R1, asm.Word),
		asm.Ja.Label("look closer"),

		asm.FnKtimeGetNs.Call().WithSymbol("new flow"),
		asm.StoreMem(asm.RFP, stackValue+valueStarted, asm.R0, asm.DWord),
		asm.LoadMem(asm.R1, asm.R6, skbLen, asm.Word),
		asm.StoreMem(asm.RFP, int16(stackValue+bytesAt), asm.R1, asm.DWord),
		asm.Mov.Reg(asm.R1, asm.R7),
		asm.Or.Imm(asm.R1, firstFlags),
		asm.StoreMem(asm.RFP, stackValue+valueFlags, asm.R1, asm.Word),
		asm.LoadMapPtr(asm.R1, flows),
		asm.Mov.Reg(asm.R2, asm.RFP),
		asm.Add.Imm(asm.R2, stackKey),
		asm.Mov.Reg(asm.R3, asm.RFP),
		asm.Add.Imm(asm.R3, stackValue),
		asm.Mov.Imm(asm.R4, int32(ebpf.UpdateNoExist)),
		asm.FnMapUpdateElem.Call(),
		asm.Mov.Imm(asm.R1, 0),
		asm.StoreMem(asm.RFP, int16(stackValue+bytesAt), asm.R1, asm.DWord),
	)

	if egress {
		ins = append(ins,
			asm.JNE.Imm(asm.R9, protocolTCP, "pass").WithSymbol("look closer"),
			asm.Mov.Reg(asm.R2, asm.R8),
			asm.Add.Imm(asm.R2, 12),
		)
		ins = append(ins, load(stackL4, 1, "pass")...)
		ins = append(ins,
			asm.LoadMem(asm.R2, asm.RFP, stackL4, asm.Byte),
			asm.RSh.Imm(asm.R2, 4),
			asm.LSh.Imm(asm.R2, 2), // length of the TCP header
			asm.Add.Reg(asm.R2, asm.R8),
		)
		ins = append(ins, load(stackL4, 6, "pass")...)
		ins = append(ins,
			asm.LoadMem(asm.R1, asm.RFP, stackL4, asm.Byte),
			asm.JEq.Imm(asm.R1, 0x16, "tls"),
			asm.LoadMem(asm.R1, asm.RFP, stackL4, asm.Word),
		)
		for _, method := range httpMethods {
			ins = append(ins, asm.JEq.Imm(asm.R1, int32(binary.NativeEndian.Uint32([]byte(method))), "request"))
		}
		ins = append(ins,
			asm.Ja.Label("pass"),

			// only requests that a tunnel passes on are looked at, not those of other programs
			asm.LoadMapPtr(asm.R1, tunnels).WithSymbol("request"),
			asm.Mov.Reg(asm.R2, asm.RFP),
			asm.Add.Imm(asm.R2, stackKey),
			asm.FnMapLookupElem.Call(),
			asm.JEq.Imm(asm.R0, 0, "pass"),
			asm.Ja.Label("hand over"),

			// a TLS record (0x16 0x03) that starts with a ClientHello (0x01)
			asm.LoadMem(asm.R1, asm.RFP, stackL4+1, asm.Byte).WithSymbol("tls"),
			asm.JNE.Imm(asm.R1, 0x03, "pass"),
			asm.LoadMem(asm.R1, asm.RFP, stackL4+5, asm.Byte),
			asm.JNE.Imm(asm.R1, 0x01, "pass"),
		)
	} else {
		// a DNS reply
		ins = append(ins,
			asm.JNE.Imm(asm.R9, protocolUDP, "pass").WithSymbol("look closer"),
			asm.LoadMem(asm.R1, asm.RFP, keyRemotePort, asm.Half),
			asm.HostTo(asm.BE, asm.R1, asm.Half),
			asm.JNE.Imm(asm.R1, 53, "pass"),
		)
	}
	return append(ins,
		asm.LoadMem(asm.R3, asm.R6, skbLen, asm.Word).WithSymbol("hand over"),
		asm.JLE.Imm(asm.R3, maxPacketBytes, "short enough"),
		asm.Mov.Imm(asm.R3, maxPacketBytes),
		asm.LSh.Imm(asm.R3, 32).WithSymbol("short enough"), // how much of the packet to append
		asm.LoadImm(asm.R1, 0xffffffff, asm.DWord),         // BPF_F_CURRENT_CPU
		asm.Or.Reg(asm.R3, asm.R1),
		asm.Mov.Reg(asm.R1, asm.R6),
		asm.LoadMapPtr(asm.R2, packets),
		asm.Mov.Reg(asm.R4, asm.RFP),
		asm.Add.Imm(asm.R4, stackValue),
		asm.Mov.Imm(asm.R5, flowValueSize+flowKeySize),
		asm.FnPerfEventOutput.Call(),

		asm.Mov.Imm(asm.R0, 1).WithSymbol("pass"),
		asm.Return(),
	)
}
