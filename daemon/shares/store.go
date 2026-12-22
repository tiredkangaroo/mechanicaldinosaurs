// Package shares stores each VM's shared folder and serves it to the VM.
//
// The files belong to Mechanical Dinosaurs, not to the host: they live in the
// daemon's data directory, in directories only the daemon's user can enter, and
// are only reached through the daemon (the console's API on one side, a WebDAV
// network drive for the VM on the other). To the host they are inert data:
//
//   - nothing here starts a process or interprets a file's contents;
//   - files are always created without execute permission (0600), and neither side
//     has a way to change a mode, or to create a link, device or socket;
//   - every path is resolved inside the folder with os.Root, so no name, "..", or
//     symbolic link can reach outside it.
//
// The package has no libvirt dependency so it can be built and tested on any OS.
package shares

import (
	"crypto/rand"
	"encoding/base32"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/tiredkangaroo/mechanicaldinosaurs/daemon/vms/vmspec"
)

const (
	// MaxGiB is the largest size limit a folder can have.
	MaxGiB = 2048

	dirMode  fs.FileMode = 0700
	fileMode fs.FileMode = 0600

	// inside <data>/shared_folders/<vm>/
	filesDir     = "files"
	uploadsDir   = "uploads"
	settingsFile = "folder.json"
)

var (
	// ErrFull means a write would take the folder over its size limit.
	ErrFull = errors.New("the shared folder is full")
	// ErrNoFolder means the VM has no shared folder.
	ErrNoFolder = fmt.Errorf("this VM has no shared folder: %w", fs.ErrNotExist)
)

type settings struct {
	// Token is the secret in the folder's network address: whoever has it can use
	// the folder from the VMs' network.
	Token     string    `json:"token"`
	MaxBytes  int64     `json:"max_bytes"`
	CreatedAt time.Time `json:"created_at"`
}

// Store is every VM's shared folder on this machine.
type Store struct {
	dir string

	mu      sync.RWMutex
	folders map[string]*Folder // by VM name
	tokens  map[string]*Folder
}

// OpenStore opens the shared folders kept in dir, creating it if needed.
func OpenStore(dir string) (*Store, error) {
	if err := os.MkdirAll(dir, dirMode); err != nil {
		return nil, err
	}
	if err := os.Chmod(dir, dirMode); err != nil {
		return nil, err
	}
	s := &Store{dir: dir, folders: map[string]*Folder{}, tokens: map[string]*Folder{}}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil, err
	}
	for _, entry := range entries {
		vm := entry.Name()
		if !entry.IsDir() || vmspec.ValidateVMName(vm) != nil {
			continue
		}
		folder, err := s.load(vm)
		if err != nil {
			slog.Error("open shared folder", "vm", vm, "error", err)
			continue
		}
		s.folders[vm] = folder
		s.tokens[folder.settings.Token] = folder
	}
	return s, nil
}

func (s *Store) load(vm string) (*Folder, error) {
	data, err := os.ReadFile(filepath.Join(s.dir, vm, settingsFile))
	if err != nil {
		return nil, err
	}
	var set settings
	if err := json.Unmarshal(data, &set); err != nil {
		return nil, fmt.Errorf("read %s: %w", settingsFile, err)
	}
	if set.Token == "" {
		return nil, fmt.Errorf("%s has no token", settingsFile)
	}
	return openFolder(vm, filepath.Join(s.dir, vm), set)
}

// Get returns a VM's folder, or ErrNoFolder.
func (s *Store) Get(vm string) (*Folder, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	if folder, ok := s.folders[vm]; ok {
		return folder, nil
	}
	return nil, ErrNoFolder
}

func (s *Store) byToken(token string) (*Folder, bool) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	folder, ok := s.tokens[token]
	return folder, ok
}

// Set gives a VM a shared folder of at most maxGiB, or changes its folder's limit.
func (s *Store) Set(vm string, maxGiB int) (*Folder, error) {
	if err := vmspec.ValidateVMName(vm); err != nil {
		return nil, fmt.Errorf("%w: %w", fs.ErrInvalid, err)
	}
	if maxGiB < 1 || maxGiB > MaxGiB {
		return nil, fmt.Errorf("%w: the size limit must be between 1 and %d GiB", fs.ErrInvalid, MaxGiB)
	}
	maxBytes := int64(maxGiB) << 30

	s.mu.Lock()
	defer s.mu.Unlock()
	dir := filepath.Join(s.dir, vm)
	if folder, ok := s.folders[vm]; ok {
		folder.mu.Lock()
		defer folder.mu.Unlock()
		set := folder.settings
		set.MaxBytes = maxBytes
		if err := saveSettings(dir, set); err != nil {
			return nil, err
		}
		folder.settings = set
		return folder, nil
	}

	set := settings{Token: newToken(), MaxBytes: maxBytes, CreatedAt: time.Now().UTC()}
	if err := os.MkdirAll(dir, dirMode); err != nil {
		return nil, err
	}
	if err := saveSettings(dir, set); err != nil {
		return nil, err
	}
	folder, err := openFolder(vm, dir, set)
	if err != nil {
		return nil, err
	}
	s.folders[vm] = folder
	s.tokens[set.Token] = folder
	return folder, nil
}

// Delete removes a VM's shared folder and everything in it.
func (s *Store) Delete(vm string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	folder, ok := s.folders[vm]
	if !ok {
		return ErrNoFolder
	}
	// stop serving it first, even if removing the files fails
	delete(s.folders, vm)
	delete(s.tokens, folder.settings.Token)
	folder.mu.Lock()
	defer folder.mu.Unlock()
	folder.root.Close()
	return os.RemoveAll(filepath.Join(s.dir, vm))
}

func saveSettings(dir string, set settings) error {
	data, err := json.Marshal(set)
	if err != nil {
		return err
	}
	tmp := filepath.Join(dir, settingsFile+".tmp")
	if err := os.WriteFile(tmp, data, fileMode); err != nil {
		return err
	}
	return os.Rename(tmp, filepath.Join(dir, settingsFile))
}

// newToken returns 80 random bits. It is short and lowercase because people may
// have to type it into a VM.
func newToken() string {
	b := make([]byte, 10)
	rand.Read(b) // never fails
	return strings.ToLower(base32.StdEncoding.EncodeToString(b))
}
