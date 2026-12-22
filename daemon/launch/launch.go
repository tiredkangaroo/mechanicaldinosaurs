// Package launch makes VMs whose operating system is already set up: pick a system,
// give it some files, and get a running VM that has them.
//
// The VM downloads the files itself, as an ordinary user. This machine never fetches
// URLs, and only stores files that are uploaded until the VM has them; see uploads.go.
//
// The package has no libvirt dependency so it can be built and tested on any OS.
package launch

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
	"unicode"

	"github.com/tiredkangaroo/mechanicaldinosaurs/daemon/vms/vmspec"
	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

// ErrNoVM is returned by a Hypervisor when there is no VM with the given name.
var ErrNoVM = errors.New("no such VM")

// VMSpec describes a VM to create.
type VMSpec struct {
	Config    server.VMConfig
	BaseImage string // the disk starts as a copy of this, or empty
	// CDs. The VM boots from the first if its disk has no system.
	BootMedia, ExtraMedia string
}

// Hypervisor is what launches need to do with VMs.
type Hypervisor interface {
	// Create makes and starts a VM. It fails if there is one with that name; beforeStart
	// runs once that is known, before anything is made.
	Create(spec VMSpec, beforeStart func() error) error
	Status(name string) (string, error) // "running", "stopped", ...
	Delete(name string) error           // the VM and its disk
	SaveDisk(name, path string) error   // writes a stopped VM's whole disk to a new file
	MaxVCPUs() uint
	CheckSize(config server.VMConfig) error
}

// what a launch is doing
const (
	statePreparing   = "preparing"   // the image is being downloaded or made
	stateStarting    = "starting"    // the VM is running but hasn't said anything yet
	stateDownloading = "downloading" // the VM is up and fetching the files
	stateReady       = "ready"
	stateFailed      = "failed"
)

const (
	maxFiles     = 20 // URLs and uploads together
	maxURLLength = 2048
)

// record is a launch as it is kept on disk, for as long as its VM exists.
type record struct {
	server.VMLaunch
	Config    server.VMConfig `json:"config"`
	Token     string          `json:"token"` // lets the VM say how it is doing, and nothing else
	BaseImage string          `json:"base_image"`

	cancel     context.CancelFunc
	writing    bool      // part of an upload is being written
	lastUpload time.Time // when the last part arrived, or the launch started
}

// Manager runs launches.
type Manager struct {
	ctx          context.Context
	vms          Hypervisor
	arch         string
	guestAddress func() (string, error) // http://host:port that VMs reach this daemon on
	imagesDir    string
	launchesDir  string
	pollInterval time.Duration

	mu          sync.Mutex
	launches    map[string]*record // by VM name
	builds      map[string]*build  // by image key
	buildTokens map[string]*build
	unreadable  bool // a launch's record couldn't be read
}

// Open loads the launches kept in dataDir, and continues those that were waiting for
// an image when the daemon stopped.
func Open(ctx context.Context, dataDir, arch string, vms Hypervisor, guestAddress func() (string, error)) (*Manager, error) {
	m := &Manager{
		ctx: ctx, vms: vms, arch: arch, guestAddress: guestAddress,
		imagesDir: filepath.Join(dataDir, "images"), launchesDir: filepath.Join(dataDir, "launches"),
		pollInterval: 3 * time.Second,
		launches:     map[string]*record{}, builds: map[string]*build{}, buildTokens: map[string]*build{},
	}
	for _, dir := range []string{m.imagesDir, m.launchesDir} {
		if err := os.MkdirAll(dir, 0755); err != nil { // QEMU's user has to get to the files in them
			return nil, err
		}
	}
	entries, err := os.ReadDir(m.launchesDir)
	if err != nil {
		return nil, err
	}
	for _, entry := range entries {
		var l record
		data, err := os.ReadFile(filepath.Join(m.launchesDir, entry.Name(), "launch.json"))
		if err == nil {
			err = json.Unmarshal(data, &l)
		}
		if err != nil || l.Name != entry.Name() {
			slog.Error("skipping a vm launch that can't be read", "name", entry.Name(), "error", err)
			m.unreadable = true
			continue
		}
		m.launches[l.Name] = &l
		if l.State == statePreparing {
			m.start(&l)
		}
	}
	return m, nil
}

func invalid(format string, args ...any) error {
	return server.ErrorResponse{Status: http.StatusBadRequest, Message: fmt.Sprintf(format, args...)}
}

func newToken() string { return strings.ToLower(rand.Text()) }

func (m *Manager) launchDir(name string) string { return filepath.Join(m.launchesDir, name) }

func (m *Manager) reportURL(token string) (string, error) {
	base, err := m.guestAddress()
	if err != nil {
		return "", fmt.Errorf("VMs can't reach this machine right now: %w", err)
	}
	return base + "/launch/" + token, nil
}

// Options is what can be launched on this machine.
func (m *Manager) Options() server.VMLaunchOptions {
	options := server.VMLaunchOptions{Arch: m.arch, MaxVCPUs: m.vms.MaxVCPUs(), Uploads: true, Systems: []server.VMLaunchSystem{}}
	for _, system := range Systems {
		if _, ok := system.Source[m.arch]; !ok {
			continue
		}
		s := server.VMLaunchSystem{ID: system.ID, Name: system.Name, Family: system.Family}
		for _, desktop := range []bool{false, true} {
			if system.Family == windows && !desktop {
				continue
			}
			img, _ := findImage(system.ID, m.arch, desktop)
			_, ready := m.currentImage(img)
			vcpus, memory, disk := img.size()
			minMemory, minDisk := img.smallest()
			s.Variants = append(s.Variants, server.VMLaunchVariant{
				Desktop: desktop, Ready: ready, VCPUs: min(vcpus, m.vms.MaxVCPUs()), MemoryMiB: memory, DiskGiB: disk,
				MinMemoryMiB: minMemory, MinDiskGiB: minDisk,
			})
		}
		options.Systems = append(options.Systems, s)
	}
	return options
}

// Launch starts making a VM and returns at once.
func (m *Manager) Launch(req server.LaunchVMReq) (*server.VMLaunch, error) {
	img, err := findImage(req.System, m.arch, req.Desktop)
	if err != nil {
		return nil, err
	}
	if img.Family == windows && !req.AcceptWindowsLicense {
		return nil, invalid("Windows can only be launched if you accept Microsoft's license terms for the evaluation version")
	}
	if len(req.URLs)+len(req.Files) > maxFiles {
		return nil, invalid("at most %d files can be given", maxFiles)
	}
	files := make([]server.VMLaunchFile, 0, len(req.URLs)+len(req.Files))
	for _, raw := range req.URLs {
		if err := checkURL(raw); err != nil {
			return nil, err
		}
		files = append(files, server.VMLaunchFile{URL: raw, State: fileWaiting})
	}
	uploadSize := int64(0)
	for _, f := range req.Files {
		name, err := uploadName(f.Name)
		if err != nil {
			return nil, err
		}
		if f.Size < 0 || f.Size > math.MaxInt64-uploadSize {
			return nil, invalid("%q has an impossible size", f.Name)
		}
		uploadSize += f.Size
		files = append(files, server.VMLaunchFile{Name: name, Size: f.Size, State: fileUploading})
	}

	config := server.VMConfig{Name: req.Name, VCPUs: req.VCPUs, MemoryMiB: req.MemoryMiB, DiskGiB: req.DiskGiB, GraphicsType: "vnc"}
	vcpus, memory, disk := img.size()
	if config.VCPUs == 0 {
		config.VCPUs = min(vcpus, m.vms.MaxVCPUs())
	}
	if config.MemoryMiB == 0 {
		config.MemoryMiB = memory
	}
	if config.DiskGiB == 0 {
		config.DiskGiB = disk
	}
	if config.Name == "" {
		config.Name = img.ID + "-" + newToken()[:4]
	}
	if err := vmspec.ValidateVMName(config.Name); err != nil {
		return nil, invalid("%s", err)
	}
	if err := m.vms.CheckSize(config); err != nil {
		return nil, invalid("%s", err)
	}
	if minMemory, minDisk := img.smallest(); config.MemoryMiB < minMemory || config.DiskGiB < minDisk {
		return nil, invalid("%s needs at least %d MiB of memory and a %d GiB disk", img.Name, minMemory, minDisk)
	}
	if uint64(uploadSize)>>30 >= uint64(config.DiskGiB) {
		return nil, invalid("the files don't fit on a %d GiB disk", config.DiskGiB)
	}
	if _, err := m.reportURL(""); err != nil {
		return nil, server.ErrorResponse{Status: http.StatusServiceUnavailable, Message: err.Error()}
	}
	switch _, err := m.vms.Status(config.Name); {
	case err == nil:
		return nil, server.ErrorResponse{Status: http.StatusConflict, Message: "there is already a VM with this name"}
	case !errors.Is(err, ErrNoVM):
		return nil, err
	}

	m.mu.Lock()
	defer m.mu.Unlock()
	if old := m.launches[config.Name]; old != nil && old.State == statePreparing {
		return nil, server.ErrorResponse{Status: http.StatusConflict, Message: "a VM with this name is already being launched"}
	}
	l := &record{
		VMLaunch: server.VMLaunch{
			Name: config.Name, System: img.ID, SystemName: img.Name, Desktop: img.desktop, Files: files,
			State: statePreparing, Step: "Starting", CreatedAt: time.Now().UTC().Format(time.RFC3339),
		},
		Config: config, Token: newToken(),
	}
	if err := os.MkdirAll(m.launchDir(l.Name), 0755); err != nil {
		return nil, err
	}
	m.removeUploads(l) // of an earlier launch that failed
	if err := m.save(l); err != nil {
		return nil, err
	}
	m.launches[l.Name] = l
	m.start(l)
	return m.describe(l), nil
}

// checkURL makes sure the VM's scripts get one plain address per line.
func checkURL(raw string) error {
	if len(raw) > maxURLLength {
		return invalid("a URL can be at most %d characters long", maxURLLength)
	}
	for _, r := range raw {
		if r > unicode.MaxASCII || unicode.IsSpace(r) || unicode.IsControl(r) {
			return invalid("%q isn't a valid URL: encode spaces and special characters", raw)
		}
	}
	u, err := vmspec.ValidateDownloadURL(raw)
	if err != nil || u.Hostname() == "" {
		return invalid("%q isn't an http or https URL", raw)
	}
	return nil
}

// save writes l's record. m.mu is held.
func (m *Manager) save(l *record) error {
	data, err := json.MarshalIndent(l, "", "  ")
	if err != nil {
		return err
	}
	file := filepath.Join(m.launchDir(l.Name), "launch.json")
	if err := os.WriteFile(file+".new", data, 0600); err != nil {
		return err
	}
	return os.Rename(file+".new", file)
}

// update changes l, unless it has been removed or replaced in the meantime.
func (m *Manager) update(l *record, change func()) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.launches[l.Name] != l {
		return
	}
	change()
	if err := m.save(l); err != nil {
		slog.Error("saving vm launch", "name", l.Name, "error", err)
	}
}

// start runs l in the background. m.mu is held, or nothing else uses m yet.
func (m *Manager) start(l *record) {
	ctx, cancel := context.WithCancel(m.ctx)
	l.cancel, l.lastUpload = cancel, time.Now()
	go func() {
		defer cancel()
		err := m.run(ctx, l)
		if err == nil || ctx.Err() != nil { // cancelled, or the daemon is stopping
			return
		}
		slog.Error("launching vm", "name", l.Name, "error", err)
		m.update(l, func() {
			l.State, l.Step, l.Error = stateFailed, "", err.Error()
			m.removeUploads(l)
		})
	}()
}

func (m *Manager) run(ctx context.Context, l *record) error {
	img, err := findImage(l.System, m.arch, l.Desktop)
	if err != nil {
		return err
	}
	base, ok := m.currentImage(img)
	if !ok {
		b := m.startBuild(img)
		if err := waitFor(ctx, b, func(string) {}); err != nil {
			return err
		}
		base = b.path
	}

	if err := m.waitForUploads(ctx, l); err != nil {
		return err
	}
	reportURL, err := m.reportURL(l.Token)
	if err != nil {
		return err
	}
	files, err := launchSeed(img, l.Name, l.Token[:12], reportURL, downloads(l.Files, reportURL))
	if err != nil {
		return err
	}
	seed := m.seedPath(l.Name, img)

	// from here on it is quick, and is not interrupted by a cancellation
	m.mu.Lock()
	defer m.mu.Unlock()
	if ctx.Err() != nil || m.launches[l.Name] != l {
		return ctx.Err()
	}
	if err := writeISO(seed, files); err != nil {
		return err
	}
	l.BaseImage = filepath.Base(base)
	err = m.vms.Create(VMSpec{Config: l.Config, BaseImage: base, BootMedia: seed}, func() error {
		l.State, l.Step = stateStarting, ""
		return m.save(l)
	})
	if err != nil {
		l.BaseImage = ""
		l.State, l.Error = stateFailed, err.Error()
		m.removeUploads(l)
		return m.save(l)
	}
	m.removeOldImages()
	return nil
}

// download is a file for the VM to fetch, and what to call it unless the server says.
type download struct{ url, name string }

func downloads(files []server.VMLaunchFile, reportURL string) []download {
	list := make([]download, len(files))
	for i, f := range files {
		if f.URL != "" {
			list[i] = download{f.URL, fileName(f.URL)}
		} else {
			list[i] = download{fmt.Sprintf("%s/files/%d", reportURL, i), f.Name}
		}
	}
	return list
}

// describe is l as the console sees it. m.mu is held.
func (m *Manager) describe(l *record) *server.VMLaunch {
	out := l.VMLaunch
	out.HasVM = l.BaseImage != "" && l.State != statePreparing
	out.Files = append([]server.VMLaunchFile{}, l.Files...)
	if l.State == statePreparing {
		if uploading(l) {
			out.Step = "Waiting for the files to be uploaded"
		}
		if img, err := findImage(l.System, m.arch, l.Desktop); err == nil {
			if b := m.builds[img.key()]; b != nil {
				out.Step, out.InstallingIn = b.progress()
			}
		}
	}
	return &out
}

// Get returns the launch a VM was made by.
func (m *Manager) Get(name string) (*server.VMLaunch, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	l := m.launches[name]
	if l == nil {
		return nil, server.ErrorResponse{Status: http.StatusNotFound, Message: "this VM wasn't launched from an image"}
	}
	return m.describe(l), nil
}

// List returns every launch, in no particular order.
func (m *Manager) List() []server.VMLaunch {
	m.mu.Lock()
	defer m.mu.Unlock()
	list := make([]server.VMLaunch, 0, len(m.launches))
	for _, l := range m.launches {
		list = append(list, *m.describe(l))
	}
	return list
}

// Cancel removes a launch that has no VM: one that is still waiting, or has failed.
func (m *Manager) Cancel(name string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	l := m.launches[name]
	if l == nil {
		return server.ErrorResponse{Status: http.StatusNotFound, Message: "no such launch"}
	}
	if l.BaseImage != "" {
		return server.ErrorResponse{Status: http.StatusConflict, Message: "the VM has been created; delete it instead"}
	}
	return m.remove(l)
}

// Forget removes what is kept about a VM that has been deleted.
func (m *Manager) Forget(name string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	l := m.launches[name]
	if l == nil || l.BaseImage == "" {
		return nil
	}
	err := m.remove(l)
	m.removeOldImages()
	return err
}

func (m *Manager) remove(l *record) error {
	if l.cancel != nil {
		l.cancel()
	}
	delete(m.launches, l.Name)
	return os.RemoveAll(m.launchDir(l.Name))
}
