package launch

import (
	"context"
	"crypto/sha256"
	"crypto/sha512"
	"encoding/hex"
	"errors"
	"fmt"
	"hash"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

// An image's file is images/<key>_<unix time it was made>.qcow2. VMs' disks only hold
// what differs from it, so an image stays for as long as a VM uses it, even after a
// newer one has been made.
var imageFileRegexp = regexp.MustCompile(`^([a-z0-9.-]+)_([0-9]+)\.qcow2$`)

const (
	linuxBuildTimeout   = time.Hour
	windowsBuildTimeout = 4 * time.Hour
	downloadTimeout     = 6 * time.Hour
)

// build is an image being made. Everyone who needs the image waits for the same one.
type build struct {
	done chan struct{} // closed when path or err is set
	path string
	err  error

	mu     sync.Mutex
	step   string
	vm     string // the VM it is being installed in, once there is one
	report chan guestReport
}

func (b *build) set(step, vm string) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.step, b.vm = step, vm
}

func (b *build) progress() (step, vm string) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.step, b.vm
}

// latestImage returns the newest image made for key, or "" if there is none.
func (m *Manager) latestImage(key string) (file string, made time.Time) {
	entries, _ := os.ReadDir(m.imagesDir)
	for _, entry := range entries {
		match := imageFileRegexp.FindStringSubmatch(entry.Name())
		if match == nil || match[1] != key {
			continue
		}
		seconds, err := strconv.ParseInt(match[2], 10, 64)
		if at := time.Unix(seconds, 0); err == nil && at.After(made) {
			file, made = filepath.Join(m.imagesDir, entry.Name()), at
		}
	}
	return file, made
}

func (m *Manager) currentImage(img image) (string, bool) {
	file, made := m.latestImage(img.key())
	return file, file != "" && time.Since(made) < img.lifetime()
}

// startBuild returns the build of img, starting it if it isn't being made already.
// Builds go on when a launch that waits for them is cancelled: the next one needs it.
func (m *Manager) startBuild(img image) *build {
	m.mu.Lock()
	defer m.mu.Unlock()
	if b := m.builds[img.key()]; b != nil {
		return b
	}
	b := &build{done: make(chan struct{}), step: "Starting", report: make(chan guestReport, 8)}
	m.builds[img.key()] = b
	go func() {
		file, err := m.makeImage(img, b)
		if err != nil {
			slog.Error("making vm image", "image", img.key(), "error", err)
		}
		m.mu.Lock()
		b.path, b.err = file, err
		delete(m.builds, img.key())
		m.mu.Unlock()
		close(b.done)
	}()
	return b
}

func (m *Manager) makeImage(img image, b *build) (string, error) {
	ctx, cancel := context.WithTimeout(m.ctx, downloadTimeout)
	defer cancel()
	final := filepath.Join(m.imagesDir, fmt.Sprintf("%s_%d.qcow2", img.key(), time.Now().Unix()))

	if !img.installed() {
		b.set("Downloading "+img.Name, "")
		return final, m.download(ctx, img, final, b)
	}

	// what to install from: the ISO, or the plain cloud image
	var base, iso string
	if img.Family == windows {
		// kept until the image is made, so that a failed attempt doesn't download it again
		iso = filepath.Join(m.imagesDir, img.key()+".iso")
		if _, err := os.Stat(iso); err != nil {
			b.set("Downloading "+img.Name, "")
			if err := m.download(ctx, img, iso, b); err != nil {
				return "", err
			}
		}
	} else {
		plain := img
		plain.desktop = false
		var ok bool
		if base, ok = m.currentImage(plain); !ok {
			b.set("Downloading "+img.Name, "")
			wait := m.startBuild(plain)
			if err := waitFor(ctx, wait, func(step string) { b.set(step, "") }); err != nil {
				return "", err
			}
			base = wait.path
		}
	}
	if err := m.install(img, b, base, iso, final); err != nil {
		return "", err
	}
	if iso != "" {
		os.Remove(iso)
	}
	return final, nil
}

func waitFor(ctx context.Context, b *build, progress func(step string)) error {
	tick := time.NewTicker(time.Second)
	defer tick.Stop()
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-b.done:
			return b.err
		case <-tick.C:
			step, _ := b.progress()
			progress(step)
		}
	}
}

// install makes an image by running a VM that sets itself up and shuts down.
func (m *Manager) install(img image, b *build, base, iso, final string) (err error) {
	timeout, step := linuxBuildTimeout, "Installing a desktop on "+img.Name+" (about 10 minutes, only the first time)"
	if img.Family == windows {
		timeout, step = windowsBuildTimeout, "Installing "+img.Name+" (about 40 minutes, only the first time)"
	}
	b.set(step, "")
	name := "prepare-" + img.key()

	// left behind if the daemon stopped during a build. the marker is what tells it from
	// a VM someone made with this name
	marker := filepath.Join(m.imagesDir, name+".building")
	if _, err := os.Stat(marker); err == nil {
		if err := m.vms.Delete(name); err != nil && !errors.Is(err, ErrNoVM) {
			return fmt.Errorf("remove the VM of an unfinished installation: %w", err)
		}
	}

	token := newToken()
	m.mu.Lock()
	m.buildTokens[token] = b
	m.mu.Unlock()
	defer func() {
		m.mu.Lock()
		delete(m.buildTokens, token)
		m.mu.Unlock()
	}()
	reportURL, err := m.reportURL(token)
	if err != nil {
		return err
	}
	files, err := buildSeed(img, token[:12], reportURL)
	if err != nil {
		return err
	}
	seed := filepath.Join(m.imagesDir, name+".iso")
	if err := writeISO(seed, files); err != nil {
		return err
	}
	defer os.Remove(seed)

	vcpus, memory, _ := img.size()
	spec := VMSpec{
		Config: server.VMConfig{
			Name: name, VCPUs: min(vcpus, m.vms.MaxVCPUs()), MemoryMiB: memory, DiskGiB: builderDiskGiB(img), GraphicsType: "vnc",
		},
		BaseImage: base, BootMedia: seed,
	}
	if iso != "" {
		spec.BootMedia, spec.ExtraMedia = iso, seed
	}
	if err := m.vms.Create(spec, func() error { return os.WriteFile(marker, nil, 0600) }); err != nil {
		return err
	}
	b.set(step, name)
	defer func() {
		if deleteErr := m.vms.Delete(name); deleteErr != nil && !errors.Is(deleteErr, ErrNoVM) {
			slog.Error("removing the vm an image was made in", "name", name, "error", deleteErr)
			return // keep the marker, so that the next build removes it
		}
		os.Remove(marker)
	}()

	ready, stopped := false, 0
	deadline := time.After(timeout)
	tick := time.NewTicker(m.pollInterval)
	defer tick.Stop()
	for {
		select {
		case <-m.ctx.Done():
			return m.ctx.Err()
		case <-deadline:
			return fmt.Errorf("installing %s took longer than %s. If this machine has a firewall, VMs must be able to reach it on %s", img.Name, timeout, reportHost(reportURL))
		case report := <-b.report:
			switch report.state {
			case stateFailed:
				return errors.New(dv(report.message, "the installation failed"))
			case stateReady:
				ready = true
			}
		case <-tick.C:
			status, err := m.vms.Status(name)
			if errors.Is(err, ErrNoVM) {
				return fmt.Errorf("the VM %s was deleted before its installation finished", name)
			}
			if err != nil || status != "stopped" {
				stopped = 0
				continue
			}
			if !ready {
				// its report could be waiting to be read, so look once more
				if stopped++; stopped < 2 {
					continue
				}
				return fmt.Errorf("the VM %s was stopped before its installation finished", name)
			}
			b.set("Saving "+img.Name+" for later launches", "")
			partial := final + ".part"
			if err := m.vms.SaveDisk(name, partial); err != nil {
				os.Remove(partial)
				return err
			}
			return os.Rename(partial, final)
		}
	}
}

func reportHost(raw string) string {
	u, err := url.Parse(raw)
	if err != nil {
		return ""
	}
	return u.Host
}

var downloadClient = &http.Client{Transport: &http.Transport{
	Proxy:                 http.ProxyFromEnvironment,
	DialContext:           (&net.Dialer{Timeout: 30 * time.Second, KeepAlive: 30 * time.Second}).DialContext,
	TLSHandshakeTimeout:   15 * time.Second,
	ResponseHeaderTimeout: 60 * time.Second,
}}

func (m *Manager) get(ctx context.Context, address string) (*http.Response, error) {
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, address, nil)
	if err != nil {
		return nil, err
	}
	response, err := downloadClient.Do(request)
	if err != nil {
		return nil, err
	}
	if response.StatusCode != http.StatusOK {
		response.Body.Close()
		return nil, fmt.Errorf("%s answered with %s", request.URL.Host, response.Status)
	}
	return response, nil
}

// download saves the system's file to target, once it is complete and its checksum,
// if the publisher has one, is right.
func (m *Manager) download(ctx context.Context, img image, target string, b *build) (err error) {
	defer func() {
		if err != nil {
			err = fmt.Errorf("downloading %s: %w", img.Name, err)
		}
	}()
	var expected string
	if img.source.Checksums != "" {
		response, err := m.get(ctx, img.source.Checksums)
		if err != nil {
			return err
		}
		list, err := io.ReadAll(io.LimitReader(response.Body, 1<<20))
		response.Body.Close()
		if err != nil {
			return err
		}
		if expected, err = findChecksum(string(list), path.Base(img.source.URL)); err != nil {
			return err
		}
	}
	response, err := m.get(ctx, img.source.URL)
	if err != nil {
		return err
	}
	defer response.Body.Close()
	file, err := os.OpenFile(target+".part", os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0644)
	if err != nil {
		return err
	}
	defer os.Remove(file.Name()) // fails once it has been renamed
	defer file.Close()

	var sum hash.Hash = sha256.New()
	if len(expected) == sha512.Size*2 {
		sum = sha512.New()
	}
	count := &countingWriter{progress: func(n int64) {
		step := fmt.Sprintf("Downloading %s: %.1f GB", img.Name, float64(n)/1e9)
		if response.ContentLength > 0 {
			step = fmt.Sprintf("Downloading %s: %.1f of %.1f GB", img.Name, float64(n)/1e9, float64(response.ContentLength)/1e9)
		}
		b.set(step, "")
	}}
	if _, err := io.Copy(io.MultiWriter(file, sum, count), response.Body); err != nil {
		return err
	}
	if got := hex.EncodeToString(sum.Sum(nil)); expected != "" && got != expected {
		return errors.New("the file doesn't match the publisher's checksum")
	}
	if err := file.Close(); err != nil {
		return err
	}
	return os.Rename(file.Name(), target)
}

type countingWriter struct {
	written  int64
	last     time.Time
	progress func(int64)
}

func (w *countingWriter) Write(p []byte) (int, error) {
	w.written += int64(len(p))
	if time.Since(w.last) > time.Second {
		w.last = time.Now()
		w.progress(w.written)
	}
	return len(p), nil
}

// removeOldImages deletes images that a newer one replaced and no VM uses. m.mu is held.
func (m *Manager) removeOldImages() {
	if m.unreadable {
		return // some launch's image is unknown: deleting it would destroy that VM's disk
	}
	used := map[string]bool{}
	for _, l := range m.launches {
		used[l.BaseImage] = true
	}
	entries, _ := os.ReadDir(m.imagesDir)
	for _, entry := range entries {
		match := imageFileRegexp.FindStringSubmatch(entry.Name())
		if match == nil || used[entry.Name()] {
			continue
		}
		if m.builds[match[1]] != nil || m.builds[match[1]+"-desktop"] != nil {
			continue
		}
		if latest, _ := m.latestImage(match[1]); latest != filepath.Join(m.imagesDir, entry.Name()) {
			slog.Info("removing a vm image that isn't used anymore", "image", entry.Name())
			os.Remove(filepath.Join(m.imagesDir, entry.Name()))
		}
	}
}

func dv(a, b string) string {
	if strings.TrimSpace(a) != "" {
		return a
	}
	return b
}
