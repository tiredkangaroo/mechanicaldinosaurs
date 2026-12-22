package launch

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"encoding/xml"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

type fakeVM struct {
	spec   VMSpec
	status string
}

type fakeHypervisor struct {
	mu  sync.Mutex
	vms map[string]*fakeVM
}

func (h *fakeHypervisor) Create(spec VMSpec, beforeStart func() error) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.vms[spec.Config.Name] != nil {
		return errors.New("there is already a VM with this name")
	}
	if err := beforeStart(); err != nil {
		return err
	}
	for _, file := range []string{spec.BaseImage, spec.BootMedia, spec.ExtraMedia} {
		if _, err := os.Stat(file); file != "" && err != nil {
			return err
		}
	}
	h.vms[spec.Config.Name] = &fakeVM{spec, "running"}
	return nil
}

func (h *fakeHypervisor) Status(name string) (string, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if vm := h.vms[name]; vm != nil {
		return vm.status, nil
	}
	return "", ErrNoVM
}

func (h *fakeHypervisor) Delete(name string) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.vms[name] == nil {
		return ErrNoVM
	}
	delete(h.vms, name)
	return nil
}

func (h *fakeHypervisor) SaveDisk(name, path string) error {
	return os.WriteFile(path, []byte("installed by "+name), 0644)
}
func (h *fakeHypervisor) MaxVCPUs() uint { return 4 }
func (h *fakeHypervisor) CheckSize(c server.VMConfig) error {
	if c.VCPUs > 4 {
		return errors.New("too many vcpus")
	}
	return nil
}

func (h *fakeHypervisor) vm(name string) *fakeVM {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.vms[name]
}

func (h *fakeHypervisor) setStatus(name, status string) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.vms[name].status = status
}

type fixture struct {
	*Manager
	hypervisor *fakeHypervisor
	dir        string
	downloads  func() int
}

// newFixture replaces the systems' real addresses with a server that has "cloud image" for all.
func newFixture(t *testing.T, checksum string) *fixture {
	t.Helper()
	var mu sync.Mutex
	downloads := 0
	files := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/SUMS" {
			fmt.Fprintf(w, "%s *image\n", checksum)
			return
		}
		mu.Lock()
		downloads++
		mu.Unlock()
		w.Write([]byte("cloud image"))
	}))
	t.Cleanup(files.Close)
	original := Systems
	t.Cleanup(func() { Systems = original })
	Systems = nil
	for _, system := range original {
		source := map[string]Source{}
		for arch, s := range system.Source {
			s.URL = files.URL + "/image"
			if s.Checksums != "" {
				s.Checksums = files.URL + "/SUMS"
			}
			source[arch] = s
		}
		system.Source = source
		Systems = append(Systems, system)
	}
	f := &fixture{hypervisor: &fakeHypervisor{vms: map[string]*fakeVM{}}, dir: t.TempDir(), downloads: func() int {
		mu.Lock()
		defer mu.Unlock()
		return downloads
	}}
	f.reopen(t)
	return f
}

func (f *fixture) reopen(t *testing.T) {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	m, err := Open(ctx, f.dir, "amd64", f.hypervisor, func() (string, error) { return "http://192.168.122.1:6338", nil })
	if err != nil {
		t.Fatal(err)
	}
	m.pollInterval = 5 * time.Millisecond
	f.Manager = m
}

func sum(s string) string { return fmt.Sprintf("%x", sha256.Sum256([]byte(s))) }

func eventually(t *testing.T, what string, check func() bool) {
	t.Helper()
	for range 1000 {
		if check() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("timed out waiting: %s", what)
}

func (f *fixture) waitState(t *testing.T, name, state string) *server.VMLaunch {
	t.Helper()
	var last *server.VMLaunch
	eventually(t, name+" to be "+state, func() bool {
		last, _ = f.Get(name)
		return last != nil && last.State == state
	})
	return last
}

func (f *fixture) post(path, body string) int {
	w := httptest.NewRecorder()
	f.ServeHTTP(w, httptest.NewRequest("POST", path, strings.NewReader(body)))
	return w.Code
}

func (f *fixture) buildToken(t *testing.T) string {
	t.Helper()
	token := ""
	eventually(t, "a build to start", func() bool {
		f.mu.Lock()
		defer f.mu.Unlock()
		for token = range f.buildTokens {
		}
		return token != ""
	})
	return token
}

func TestLinuxLaunch(t *testing.T) {
	f := newFixture(t, sum("cloud image"))
	urls := []string{"https://example.com/a.sh?x=1&y=$(id)", "https://example.com/b"}
	if _, err := f.Launch(server.LaunchVMReq{System: "debian-13", Name: "box", URLs: urls}); err != nil {
		t.Fatal(err)
	}
	f.waitState(t, "box", stateStarting)
	vm := f.hypervisor.vm("box")
	if c := vm.spec.Config; c.VCPUs != 2 || c.MemoryMiB != 2048 || c.DiskGiB != 40 || c.GraphicsType != "vnc" {
		t.Errorf("config = %+v", c)
	}
	if filepath.Base(vm.spec.BootMedia) != "debian-13.iso" {
		t.Errorf("boot media = %s", vm.spec.BootMedia)
	}

	token := f.launches["box"].Token
	if code := f.post("/launch/wrong", "state ready"); code != 404 {
		t.Errorf("wrong token = %d", code)
	}
	if code := f.post("/launch/"+token, "state deleted"); code != 400 {
		t.Errorf("unknown state = %d", code)
	}
	report := "state downloading\nfile 0 ok a.sh\x1b[31m\nfile 7 ok nope\nfile -1 ok nope\n"
	if code := f.post("/launch/"+token, report); code != 204 {
		t.Errorf("report = %d", code)
	}
	l, _ := f.Get("box")
	if l.State != stateDownloading || l.Files[0].Name != "a.sh[31m" || l.Files[0].State != "done" || l.Files[1].State != "waiting" {
		t.Errorf("after a report: %+v", l)
	}
	f.post("/launch/"+token, "state ready\nfile 0 ok a.sh\nfile 1 failed curl: (22) 404")
	f.post("/launch/"+token, "state failed\nmessage changed my mind") // too late
	l, _ = f.Get("box")
	if l.State != stateReady || l.Files[1].State != "failed" || l.Files[1].Error != "curl: (22) 404" {
		t.Errorf("finished: %+v", l)
	}

	// the second launch uses the same image, and it all survives a restart
	f.Launch(server.LaunchVMReq{System: "debian-13", Name: "box2"})
	f.waitState(t, "box2", stateStarting)
	if n := f.downloads(); n != 1 {
		t.Errorf("downloaded %d times", n)
	}
	f.reopen(t)
	if l, err := f.Get("box"); err != nil || l.State != stateReady {
		t.Errorf("after a restart: %+v, %v", l, err)
	}
	if err := f.Cancel("box"); err == nil {
		t.Error("cancelled a launch that has a VM")
	}
	f.hypervisor.Delete("box")
	if err := f.Forget("box"); err != nil {
		t.Error(err)
	}
	if _, err := os.Stat(f.launchDir("box")); !os.IsNotExist(err) {
		t.Error("the launch's files are still there")
	}
}

func TestDesktopImageIsMadeOnce(t *testing.T) {
	f := newFixture(t, sum("cloud image"))
	for _, name := range []string{"one", "two"} {
		if _, err := f.Launch(server.LaunchVMReq{System: "ubuntu-26.04", Desktop: true, Name: name}); err != nil {
			t.Fatal(err)
		}
	}
	token := f.buildToken(t)
	eventually(t, "the installing vm", func() bool { l, _ := f.Get("one"); return l.InstallingIn == "prepare-ubuntu-26.04-desktop" })
	if code := f.post("/launch/"+token, "state ready"); code != 204 {
		t.Fatalf("report = %d", code)
	}
	time.Sleep(30 * time.Millisecond)
	if l, _ := f.Get("one"); l.State != statePreparing {
		t.Fatalf("used the image before its VM stopped: %+v", l)
	}
	f.hypervisor.setStatus("prepare-ubuntu-26.04-desktop", "stopped")
	for _, name := range []string{"one", "two"} {
		f.waitState(t, name, stateStarting)
		data, _ := os.ReadFile(f.hypervisor.vm(name).spec.BaseImage)
		if string(data) != "installed by prepare-ubuntu-26.04-desktop" {
			t.Errorf("%s started from %q", name, data)
		}
	}
	if f.hypervisor.vm("prepare-ubuntu-26.04-desktop") != nil {
		t.Error("the installing VM is still there")
	}
	if left, _ := filepath.Glob(filepath.Join(f.imagesDir, "prepare-*")); len(left) != 0 {
		t.Errorf("left behind: %v", left)
	}
}

func TestInstallationFailures(t *testing.T) {
	const vm = "prepare-windows-11"
	for name, test := range map[string]struct {
		act  func(f *fixture, token string)
		want string
	}{
		"reported": {func(f *fixture, token string) { f.post("/launch/"+token, "state failed\nmessage no drivers") }, "no drivers"},
		"stopped":  {func(f *fixture, _ string) { f.hypervisor.setStatus(vm, "stopped") }, "was stopped"},
		"deleted":  {func(f *fixture, _ string) { f.hypervisor.Delete(vm) }, "was deleted"},
	} {
		t.Run(name, func(t *testing.T) {
			f := newFixture(t, "")
			if _, err := f.Launch(server.LaunchVMReq{System: "windows-11", Name: "win", AcceptWindowsLicense: true}); err != nil {
				t.Fatal(err)
			}
			token := f.buildToken(t)
			eventually(t, "the installing vm", func() bool { return f.hypervisor.vm(vm) != nil })
			if spec := f.hypervisor.vm(vm).spec; spec.BaseImage != "" || filepath.Base(spec.BootMedia) != "windows-11.iso" || spec.ExtraMedia == "" {
				t.Errorf("spec = %+v", spec)
			}
			test.act(f, token)
			if l := f.waitState(t, "win", stateFailed); !strings.Contains(l.Error, test.want) {
				t.Errorf("error = %q", l.Error)
			}
			eventually(t, "the VM to be removed", func() bool { return f.hypervisor.vm(vm) == nil })
			if err := f.Cancel("win"); err != nil {
				t.Error(err)
			}
		})
	}
}

func TestRestartDuringInstallation(t *testing.T) {
	f := newFixture(t, sum("cloud image"))
	f.Launch(server.LaunchVMReq{System: "debian-13", Desktop: true, Name: "box"})
	first := f.buildToken(t)
	eventually(t, "the installing vm", func() bool { return f.hypervisor.vm("prepare-debian-13-desktop") != nil })
	old := f.hypervisor.vm("prepare-debian-13-desktop")
	// the daemon is killed: it doesn't clean up, and a new one finds what is on disk
	dir := f.dir
	f.dir = t.TempDir()
	if err := os.CopyFS(f.dir, os.DirFS(dir)); err != nil {
		t.Fatal(err)
	}
	f.hypervisor = &fakeHypervisor{vms: map[string]*fakeVM{"prepare-debian-13-desktop": old}}
	f.reopen(t)
	if second := f.buildToken(t); second == first {
		t.Error("the old build's token still works")
	}
	eventually(t, "a new installing vm", func() bool {
		vm := f.hypervisor.vm("prepare-debian-13-desktop")
		return vm != nil && vm != old
	})
}

func TestChecksumMismatch(t *testing.T) {
	f := newFixture(t, sum("something else"))
	f.Launch(server.LaunchVMReq{System: "debian-13", Name: "box"})
	if l := f.waitState(t, "box", stateFailed); !strings.Contains(l.Error, "checksum") {
		t.Errorf("error = %q", l.Error)
	}
	if left, _ := os.ReadDir(f.imagesDir); len(left) != 0 {
		t.Errorf("kept a bad download: %v", left)
	}
}

func TestOldImages(t *testing.T) {
	f := newFixture(t, sum("cloud image"))
	at := func(age time.Duration) string {
		return filepath.Join(f.imagesDir, fmt.Sprintf("debian-13_%d.qcow2", time.Now().Add(-age).Unix()))
	}
	unused, used := at(200*24*time.Hour), at(100*24*time.Hour)
	os.WriteFile(unused, nil, 0644)
	os.WriteFile(used, nil, 0644)
	f.launches["old"] = &record{VMLaunch: server.VMLaunch{Name: "old", State: stateReady}, BaseImage: filepath.Base(used)}
	f.Launch(server.LaunchVMReq{System: "debian-13", Name: "box"})
	f.waitState(t, "box", stateStarting)
	if f.hypervisor.vm("box").spec.BaseImage == used {
		t.Error("used an image that is too old")
	}
	if _, err := os.Stat(used); err != nil {
		t.Error("deleted an image a VM still needs")
	}
	if _, err := os.Stat(unused); err == nil {
		t.Error("kept an image nobody needs")
	}
	f.Forget("old")
	if _, err := os.Stat(used); err == nil {
		t.Error("kept an image after its last VM was deleted")
	}

	// with a record that can't be read, nothing is safe to delete
	os.WriteFile(used, nil, 0644)
	os.MkdirAll(f.launchDir("broken"), 0755)
	f.reopen(t)
	f.mu.Lock()
	f.removeOldImages()
	f.mu.Unlock()
	if _, err := os.Stat(used); err != nil {
		t.Error("deleted an image without knowing who uses it")
	}
}

func TestRefusedLaunches(t *testing.T) {
	f := newFixture(t, sum("cloud image"))
	f.hypervisor.vms["taken"] = &fakeVM{}
	for name, req := range map[string]server.LaunchVMReq{
		"unknown system": {System: "macos"},
		"license":        {System: "windows-11"},
		"scheme":         {System: "debian-13", URLs: []string{"file:///etc/passwd"}},
		"line break":     {System: "debian-13", URLs: []string{"https://a.com/\nhttps://b.com"}},
		"space":          {System: "debian-13", URLs: []string{"https://a.com/a b"}},
		"no host":        {System: "debian-13", URLs: []string{"https://:80/a"}},
		"too many":       {System: "debian-13", URLs: make([]string, 21)},
		"too many both":  {System: "debian-13", URLs: []string{"https://a.com/"}, Files: make([]server.VMLaunchUpload, 20)},
		"file name":      {System: "debian-13", Files: []server.VMLaunchUpload{{Name: ".."}}},
		"negative size":  {System: "debian-13", Files: []server.VMLaunchUpload{{Name: "a", Size: -1}}},
		"too big":        {System: "debian-13", Files: []server.VMLaunchUpload{{Name: "a", Size: 1 << 60}, {Name: "b", Size: 40 << 30}}},
		"name":           {System: "debian-13", Name: "../x"},
		"taken":          {System: "debian-13", Name: "taken"},
		"vcpus":          {System: "debian-13", VCPUs: 5},
		"small disk":     {System: "windows-11", AcceptWindowsLicense: true, DiskGiB: 20},
	} {
		if _, err := f.Launch(req); err == nil {
			t.Errorf("%s: accepted", name)
		} else if e := (server.ErrorResponse{}); !errors.As(err, &e) || e.Status >= 500 {
			t.Errorf("%s: %v", name, err)
		}
	}
	f.arch = "arm64"
	if _, err := f.Launch(server.LaunchVMReq{System: "windows-11", AcceptWindowsLicense: true}); err == nil {
		t.Error("launched Windows on ARM")
	}
}

func TestSeeds(t *testing.T) {
	img, _ := findImage("debian-13", "arm64", false)
	seed, err := launchSeed(img, "My.Box", "abc", "http://h/launch/t",
		downloads([]server.VMLaunchFile{{URL: "https://a/$(reboot)'\""}, {Name: "my app.exe"}}, "http://h/launch/t"))
	if err != nil {
		t.Fatal(err)
	}
	body, ok := strings.CutPrefix(string(seed["user-data"]), "#cloud-config\n")
	var config struct {
		Hostname string      `json:"hostname"`
		Files    []cloudFile `json:"write_files"`
	}
	if err := json.Unmarshal([]byte(body), &config); !ok || err != nil {
		t.Fatal(err)
	}
	if config.Hostname != "my-box" {
		t.Errorf("hostname = %q", config.Hostname)
	}
	list, _ := base64.StdEncoding.DecodeString(config.Files[1].Content)
	if string(list) != "https://a/$(reboot)'\"\t$(reboot)'_\nhttp://h/launch/t/files/1\tmy app.exe\n" {
		t.Errorf("urls = %q", list)
	}

	win, _ := findImage("windows-server-2025", "amd64", false)
	seed, _ = buildSeed(win, "abc", "http://h/launch/t")
	answers := string(seed["autounattend.xml"])
	if strings.Contains(answers, "@") || !strings.Contains(answers, "<Value>2</Value>") {
		t.Error("placeholders are left in the answer file")
	}
	if err := xml.Unmarshal(seed["autounattend.xml"], new(struct{})); err != nil {
		t.Error(err)
	}
	for name, want := range map[string]string{"windows-server-2025-ab12": "windows-server", "1234": "vm-1234", "A.b": "a-b"} {
		if got := windowsComputerName(name); got != want {
			t.Errorf("windowsComputerName(%q) = %q", name, got)
		}
	}
}

func TestFileName(t *testing.T) {
	for raw, want := range map[string]string{
		"https://a.com": "", "https://a.com/": "", "https://a.com/x/": "", "https://a.com/x/..": "",
		"https://a.com/My%20App.exe?x=1": "My App.exe", "https://a.com/a%2F..%2Fb": "a_.._b", "https://a.com/.profile": "profile",
	} {
		if got := fileName(raw); got != want {
			t.Errorf("fileName(%q) = %q, want %q", raw, got, want)
		}
	}
}

func TestFindChecksum(t *testing.T) {
	list := "# comment\nAA *a.img\nbb  b.qcow2\nSHA256 (c.qcow2) = cc\n"
	for file, want := range map[string]string{"a.img": "aa", "b.qcow2": "bb", "c.qcow2": "cc"} {
		if got, err := findChecksum(list, file); got != want || err != nil {
			t.Errorf("%s: %q, %v", file, got, err)
		}
	}
	if _, err := findChecksum(list, "d"); err == nil {
		t.Error("found a file that isn't listed")
	}
}
