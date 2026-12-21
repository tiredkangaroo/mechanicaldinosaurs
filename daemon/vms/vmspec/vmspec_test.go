package vmspec

import (
	"encoding/xml"
	"io"
	"net/url"
	"path/filepath"
	"strings"
	"testing"
)

func TestValidateVMName(t *testing.T) {
	valid := []string{"a", "vm1", "my-vm", "ubuntu.22", "A-b.c", strings.Repeat("a", MaxVMNameLength)}
	for _, n := range valid {
		if err := ValidateVMName(n); err != nil {
			t.Errorf("ValidateVMName(%q) = %v, want nil", n, err)
		}
	}
	invalid := []string{
		"", ".", "..", "-vm", ".hidden", "a/b", "../x", "/abs", "a b", "a_b",
		"x'y", `x"y`, "x<y>", "x&y", "vm\n", strings.Repeat("a", MaxVMNameLength+1),
	}
	for _, n := range invalid {
		if err := ValidateVMName(n); err == nil {
			t.Errorf("ValidateVMName(%q) = nil, want error", n)
		}
	}
}

func TestValidateFileName(t *testing.T) {
	valid := []string{"ubuntu-24.04-desktop-amd64.iso", "debian_12.iso", "a", "Win11.iso"}
	for _, n := range valid {
		if err := ValidateFileName(n); err != nil {
			t.Errorf("ValidateFileName(%q) = %v, want nil", n, err)
		}
	}
	invalid := []string{
		"", ".", "..", "../../dev/sda", "/dev/sda", "..iso", "a..iso", "dir/x.iso", `dir\x.iso`,
		".hidden.iso", "x'.iso", `x".iso`, "x<y>.iso", "x&y.iso", "x y.iso", "x\x00.iso",
		strings.Repeat("a", 256),
	}
	for _, n := range invalid {
		if err := ValidateFileName(n); err == nil {
			t.Errorf("ValidateFileName(%q) = nil, want error", n)
		}
	}
}

func TestResolveInDir(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "boot_files")
	p, err := ResolveInDir(dir, "ubuntu.iso")
	if err != nil || p != filepath.Join(dir, "ubuntu.iso") {
		t.Fatalf("ResolveInDir valid = %q, %v", p, err)
	}
	for _, n := range []string{"../../dev/sda", "/dev/sda", "..", "../boot_files/x.iso", "sub/x.iso", ""} {
		if p, err := ResolveInDir(dir, n); err == nil {
			t.Errorf("ResolveInDir(%q) = %q, want error", n, p)
		}
	}
}

func TestValidateGraphicsType(t *testing.T) {
	for in, want := range map[string]string{"": "spice", "spice": "spice", "vnc": "vnc"} {
		got, err := ValidateGraphicsType(in)
		if err != nil || got != want {
			t.Errorf("ValidateGraphicsType(%q) = %q, %v; want %q", in, got, err, want)
		}
	}
	for _, in := range []string{"none", "VNC", "vnc' autoport='no", "spice/><x/>"} {
		if _, err := ValidateGraphicsType(in); err == nil {
			t.Errorf("ValidateGraphicsType(%q) = nil error, want error", in)
		}
	}
}

func TestPresetISOName(t *testing.T) {
	got, err := PresetISOName("ubuntu-server", "24.04.1")
	if err != nil || got != "ubuntu-server-24.04.1.iso" {
		t.Fatalf("PresetISOName valid = %q, %v", got, err)
	}
	bad := [][2]string{
		{"ubuntu-server", "a/../../etc/cron.d/x"},
		{"ubuntu-server", ".."},
		{"ubuntu-server", "1..2"},
		{"ubuntu-server", ""},
		{"", "24.04"},
		{"../etc", "1"},
		{"debian", "12 x"},
		{"debian", "12?x=1"},
		{"debian", "12#"},
	}
	for _, b := range bad {
		if got, err := PresetISOName(b[0], b[1]); err == nil {
			t.Errorf("PresetISOName(%q, %q) = %q, want error", b[0], b[1], got)
		}
	}
}

func TestValidateDownloadURL(t *testing.T) {
	for _, s := range []string{"https://example.com/a.iso", "http://example.com/a.iso"} {
		if _, err := ValidateDownloadURL(s); err != nil {
			t.Errorf("ValidateDownloadURL(%q) = %v", s, err)
		}
	}
	for _, s := range []string{"file:///etc/shadow", "ftp://example.com/a.iso", "gopher://x/", "/local/path.iso", "https:///nohost.iso", "://bad"} {
		if _, err := ValidateDownloadURL(s); err == nil {
			t.Errorf("ValidateDownloadURL(%q) = nil, want error", s)
		}
	}
}

func TestISONameFromURL(t *testing.T) {
	cases := map[string]string{
		"https://example.com/isos/ubuntu-24.04.iso": "ubuntu-24.04.iso",
		"https://example.com/isos/ubuntu.ISO":       "ubuntu.ISO",
		"https://example.com/download?id=3":         "download.iso",
		"https://example.com/":                      "iso-downloaded-from-example.com.iso",
		"https://example.com":                       "iso-downloaded-from-example.com.iso",
		// percent-encoded separators decode into the path; only the last segment is kept
		"https://example.com/x/..%2F..%2Fetc%2Fcron.d%2Fjob": "job.iso",
	}
	for raw, want := range cases {
		u, err := ValidateDownloadURL(raw)
		if err != nil {
			t.Fatalf("ValidateDownloadURL(%q): %v", raw, err)
		}
		got, err := ISONameFromURL(u)
		if err != nil || got != want {
			t.Errorf("ISONameFromURL(%q) = %q, %v; want %q", raw, got, err, want)
		}
	}
	for _, raw := range []string{
		"https://example.com/x/..",
		"https://example.com/x/%2E%2E",
		"https://example.com/a%27b.iso",
		"https://example.com/a%3Cb%3E.iso",
		"https://example.com/.hidden",
	} {
		u, err := url.Parse(raw)
		if err != nil {
			t.Fatal(err)
		}
		if got, err := ISONameFromURL(u); err == nil {
			t.Errorf("ISONameFromURL(%q) = %q, want error", raw, got)
		}
	}
}

func TestEscape(t *testing.T) {
	got := Escape(`a'b"c<d>e&f`)
	if strings.ContainsAny(got, `'"<>`) || strings.Contains(got, "&f") {
		t.Errorf("Escape left special characters: %q", got)
	}
}

// elementPaths returns the path of every element in doc, e.g. "domain/devices/disk/source".
func elementPaths(t *testing.T, doc string) map[string]int {
	t.Helper()
	d := xml.NewDecoder(strings.NewReader(doc))
	var stack []string
	paths := map[string]int{}
	for {
		tok, err := d.Token()
		if err == io.EOF {
			break
		}
		if err != nil {
			t.Fatalf("generated XML does not parse: %v\n%s", err, doc)
		}
		switch el := tok.(type) {
		case xml.StartElement:
			if el.Name.Space != "" {
				t.Errorf("unexpected namespaced element %s:%s", el.Name.Space, el.Name.Local)
			}
			stack = append(stack, el.Name.Local)
			paths[strings.Join(stack, "/")]++
		case xml.EndElement:
			stack = stack[:len(stack)-1]
		}
	}
	return paths
}

func params(name, iso, graphics string) DomainParams {
	return DomainParams{
		Name: name, MemoryMiB: 1024, VCPUs: 2, Arch: "x86_64", MachineType: "q35",
		ExtraFeaturesXML: "<apic/>", DiskPath: "/data/disks/" + name + ".qcow2",
		DiskDevPrefix: "sd", DiskBus: "sata", BootDiskDevice: "cdrom",
		ISOPath: iso, DriversISOPath: "/data/drivers/virtio-win.iso", GraphicsType: graphics,
	}
}

func TestDomainXMLEscapesInterpolatedValues(t *testing.T) {
	baseline := elementPaths(t, DomainXML(params("vm1", "/data/boot_files/ubuntu.iso", "spice")))

	evilName := `x</name><devices><disk type='file'><source file='/dev/sda'/></disk></devices><name>y`
	evilISO := `/data/boot_files/a.iso'/></disk><qemu:commandline xmlns:qemu='http://libvirt.org/schemas/domain/qemu/1.0'><qemu:arg value='-x'/></qemu:commandline><disk><source file='b`
	evilGraphics := `vnc' passwd='x'/><qemu:commandline/><graphics type='vnc`
	doc := DomainXML(params(evilName, evilISO, evilGraphics))
	got := elementPaths(t, doc)

	if len(got) != len(baseline) {
		t.Errorf("element set changed: got %d distinct paths, want %d", len(got), len(baseline))
	}
	for p, n := range got {
		if baseline[p] != n {
			t.Errorf("element %q appears %d times, want %d", p, n, baseline[p])
		}
	}

	// The values must round-trip as plain data.
	var dom struct {
		Name    string `xml:"name"`
		Devices struct {
			Disks []struct {
				Source struct {
					File string `xml:"file,attr"`
				} `xml:"source"`
			} `xml:"disk"`
			Graphics struct {
				Type string `xml:"type,attr"`
			} `xml:"graphics"`
		} `xml:"devices"`
	}
	if err := xml.Unmarshal([]byte(doc), &dom); err != nil {
		t.Fatal(err)
	}
	if dom.Name != evilName {
		t.Errorf("name = %q, want %q", dom.Name, evilName)
	}
	if len(dom.Devices.Disks) != 3 || dom.Devices.Disks[1].Source.File != evilISO {
		t.Errorf("boot ISO source not preserved as data: %+v", dom.Devices.Disks)
	}
	if dom.Devices.Graphics.Type != evilGraphics {
		t.Errorf("graphics type = %q", dom.Devices.Graphics.Type)
	}
}
