package launch

import (
	"bytes"
	"encoding/binary"
	"fmt"
	"os"
	"sort"
	"time"
	"unicode/utf16"
)

const sectorSize = 2048

// volumeLabel is what cloud-init and the Windows scripts look for.
const volumeLabel = "cidata"

// writeISO writes a CD image with the given files in its top directory: how a new VM
// is told what to do. Names are kept as they are in the Joliet directory, which both
// Linux and Windows read; the ISO 9660 one only has placeholders.
func writeISO(path string, files map[string][]byte) error {
	image, err := buildISO(files, time.Now().UTC())
	if err != nil {
		return err
	}
	return os.WriteFile(path, image, 0644)
}

func buildISO(files map[string][]byte, now time.Time) ([]byte, error) {
	names := make([]string, 0, len(files))
	for name := range files {
		if name == "" || len(name) > 64 {
			return nil, fmt.Errorf("bad file name for a CD image: %q", name)
		}
		names = append(names, name)
	}
	sort.Strings(names)

	const (
		pathTables = 19 // four of one sector each: little and big endian, plain and Joliet
		plainRoot  = pathTables + 4
	)
	// a directory's size only depends on its names, so lay it out once to measure it
	plainName := func(i int) []byte { return fmt.Appendf(nil, "FILE%04d.;1", i) }
	jolietName := func(i int) []byte { return ucs2(names[i]) }
	sizes := make([]int, len(names))
	locations := make([]uint32, len(names))
	directory := func(at uint32, length int, name func(int) []byte) []byte {
		var out []byte
		add := func(id []byte, location uint32, size int, flags byte) {
			record := directoryRecord(id, location, size, flags, now)
			if room := sectorSize - len(out)%sectorSize; len(record) > room {
				out = append(out, make([]byte, room)...) // records don't cross sectors
			}
			out = append(out, record...)
		}
		add([]byte{0}, at, length, 2)
		add([]byte{1}, at, length, 2)
		for i := range names {
			add(name(i), locations[i], sizes[i], 0)
		}
		return pad(out)
	}
	plainSize := len(directory(0, 0, plainName))
	jolietSize := len(directory(0, 0, jolietName))
	jolietRoot := uint32(plainRoot + plainSize/sectorSize)
	next := jolietRoot + uint32(jolietSize/sectorSize)
	for i, name := range names {
		sizes[i], locations[i] = len(files[name]), next
		next += uint32((len(files[name]) + sectorSize - 1) / sectorSize)
	}

	var out bytes.Buffer
	out.Write(make([]byte, 16*sectorSize))
	out.Write(volumeDescriptor(false, next, pathTables, plainRoot, plainSize, now))
	out.Write(volumeDescriptor(true, next, pathTables+2, jolietRoot, jolietSize, now))
	out.Write(pad([]byte("\xffCD001\x01")))
	for _, root := range []uint32{plainRoot, jolietRoot} {
		for _, order := range []binary.AppendByteOrder{binary.LittleEndian, binary.BigEndian} {
			table := order.AppendUint32([]byte{1, 0}, root)
			out.Write(pad(append(order.AppendUint16(table, 1), 0, 0)))
		}
	}
	out.Write(directory(plainRoot, plainSize, plainName))
	out.Write(directory(jolietRoot, jolietSize, jolietName))
	for _, name := range names {
		out.Write(pad(files[name]))
	}
	return out.Bytes(), nil
}

func volumeDescriptor(joliet bool, sectors, pathTable, root uint32, rootSize int, now time.Time) []byte {
	d := make([]byte, sectorSize)
	text := func(from, to int, s string) {
		if !joliet {
			copy(d[from:to], bytes.Repeat([]byte(" "), to-from))
			copy(d[from:to], s)
			return
		}
		for i := from; i+1 < to; i += 2 {
			d[i+1] = ' '
		}
		copy(d[from:to], ucs2(s))
	}
	d[0] = 1
	copy(d[1:], "CD001\x01")
	text(8, 40, "")
	text(40, 72, volumeLabel)
	if joliet {
		d[0] = 2
		copy(d[88:], "%/E") // UCS-2 level 3
	}
	copy(d[80:], both32(sectors))
	copy(d[120:], both16(1))
	copy(d[124:], both16(1))
	copy(d[128:], both16(sectorSize))
	copy(d[132:], both32(10)) // the path table has one entry: the top directory
	binary.LittleEndian.PutUint32(d[140:], pathTable)
	binary.BigEndian.PutUint32(d[148:], pathTable+1)
	copy(d[156:], directoryRecord([]byte{0}, root, rootSize, 2, now))
	text(190, 813, "")
	stamp := now.Format("20060102150405") + "00"
	copy(d[813:], stamp) // created
	copy(d[830:], stamp) // modified
	copy(d[847:], "0000000000000000")
	copy(d[864:], "0000000000000000")
	d[881] = 1
	return d
}

func directoryRecord(id []byte, location uint32, size int, flags byte, now time.Time) []byte {
	length := 33 + len(id)
	length += length % 2
	r := make([]byte, length)
	r[0] = byte(length)
	copy(r[2:], both32(location))
	copy(r[10:], both32(uint32(size)))
	copy(r[18:], []byte{byte(now.Year() - 1900), byte(now.Month()), byte(now.Day()), byte(now.Hour()), byte(now.Minute()), byte(now.Second()), 0})
	r[25] = flags
	copy(r[28:], both16(1))
	r[32] = byte(len(id))
	copy(r[33:], id)
	return r
}

func both16(v uint16) []byte {
	return binary.BigEndian.AppendUint16(binary.LittleEndian.AppendUint16(nil, v), v)
}

func both32(v uint32) []byte {
	return binary.BigEndian.AppendUint32(binary.LittleEndian.AppendUint32(nil, v), v)
}

func ucs2(s string) []byte {
	var out []byte
	for _, unit := range utf16.Encode([]rune(s)) {
		out = binary.BigEndian.AppendUint16(out, unit)
	}
	return out
}

func pad(b []byte) []byte {
	if over := len(b) % sectorSize; over > 0 {
		b = append(b[:len(b):len(b)], make([]byte, sectorSize-over)...)
	}
	return b
}
