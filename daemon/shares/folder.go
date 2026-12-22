package shares

import (
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"regexp"
	"slices"
	"strings"
	"sync"
	"syscall"
	"time"
	"unicode"
	"unicode/utf8"

	"golang.org/x/net/webdav"
)

// abandonedAfter is how long an unfinished upload is kept for its next chunk.
const abandonedAfter = 24 * time.Hour

var uploadIDRegexp = regexp.MustCompile(`^[A-Za-z0-9-]{8,64}$`)

// Folder is one VM's shared folder. The VM and the console use it at the same time.
type Folder struct {
	VM   string
	root *os.Root // <data>/shared_folders/<vm>; see filesDir and uploadsDir
	dav  *webdav.Handler

	// mu guards the fields below and is held while the folder's contents change,
	// so that used stays right.
	mu        sync.Mutex
	settings  settings
	used      int64           // bytes in files, unfinished uploads included
	uploading map[string]bool // upload IDs with a chunk being written
}

func openFolder(vm, dir string, set settings) (*Folder, error) {
	root, err := os.OpenRoot(dir)
	if err != nil {
		return nil, err
	}
	f := &Folder{VM: vm, root: root, settings: set, uploading: map[string]bool{}}
	// uploads don't survive a restart
	if err := root.RemoveAll(uploadsDir); err != nil {
		root.Close()
		return nil, err
	}
	for _, d := range []string{filesDir, uploadsDir} {
		if err := root.MkdirAll(d, dirMode); err != nil {
			root.Close()
			return nil, err
		}
	}
	if f.used, err = f.sizeOf(filesDir); err != nil {
		root.Close()
		return nil, err
	}
	f.dav = newDAVHandler(f)
	return f, nil
}

// Usage returns the bytes used and the folder's limit.
func (f *Folder) Usage() (used, limit int64) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.used, f.settings.MaxBytes
}

// resolve turns a path given by a person or a VM into a path below root.
// "" and "/" are the shared folder itself.
func resolve(name string) (string, error) {
	name = strings.TrimSuffix(strings.TrimPrefix(name, "/"), "/")
	if name == "" {
		return filesDir, nil
	}
	for _, part := range strings.Split(name, "/") {
		if err := validateName(part); err != nil {
			return "", err
		}
	}
	return path.Join(filesDir, name), nil
}

func validateName(name string) error {
	switch {
	case name == "" || name == "." || name == "..":
		return fmt.Errorf("%w: %q is not a file name", fs.ErrInvalid, name)
	case len(name) > 255:
		return fmt.Errorf("%w: names can be at most 255 bytes long", fs.ErrInvalid)
	case !utf8.ValidString(name) || strings.ContainsRune(name, '\\') || strings.ContainsFunc(name, unicode.IsControl):
		return fmt.Errorf("%w: %q has characters that can't be used in a name", fs.ErrInvalid, name)
	}
	return nil
}

// resolveEntry is resolve for operations that make no sense on the folder itself.
func resolveEntry(name string) (string, error) {
	p, err := resolve(name)
	if err == nil && p == filesDir {
		return "", fmt.Errorf("%w: choose a file or folder inside the shared folder", fs.ErrInvalid)
	}
	return p, err
}

// sizeOf adds up the files at and below p.
func (f *Folder) sizeOf(p string) (int64, error) {
	var total int64
	err := fs.WalkDir(f.root.FS(), p, func(_ string, d fs.DirEntry, err error) error {
		if err != nil {
			if errors.Is(err, fs.ErrNotExist) {
				return nil
			}
			return err
		}
		if d.Type().IsRegular() {
			if info, err := d.Info(); err == nil {
				total += info.Size()
			}
		}
		return nil
	})
	return total, err
}

// List returns what is directly inside a folder: folders first, then by name.
func (f *Folder) List(name string) ([]fs.FileInfo, error) {
	p, err := resolve(name)
	if err != nil {
		return nil, err
	}
	dir, err := f.root.Open(p)
	if err != nil {
		return nil, err
	}
	defer dir.Close()
	entries, err := dir.Readdir(-1)
	if err != nil {
		return nil, err
	}
	entries = plainEntries(entries)
	slices.SortFunc(entries, func(a, b fs.FileInfo) int {
		if a.IsDir() != b.IsDir() {
			if a.IsDir() {
				return -1
			}
			return 1
		}
		if c := strings.Compare(strings.ToLower(a.Name()), strings.ToLower(b.Name())); c != 0 {
			return c
		}
		return strings.Compare(a.Name(), b.Name())
	})
	return entries, nil
}

// plainEntries drops anything that isn't a file or a folder. Neither the console
// nor a VM can create such an entry, but someone on the host could.
func plainEntries(entries []fs.FileInfo) []fs.FileInfo {
	return slices.DeleteFunc(entries, func(e fs.FileInfo) bool { return !e.IsDir() && !e.Mode().IsRegular() })
}

// Open opens a file for reading.
func (f *Folder) Open(name string) (*os.File, fs.FileInfo, error) {
	p, err := resolveEntry(name)
	if err != nil {
		return nil, nil, err
	}
	// Stat first: opening something like a named pipe would block
	info, err := f.root.Lstat(p)
	if err != nil {
		return nil, nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, nil, fmt.Errorf("%w: %s is not a file", fs.ErrInvalid, path.Base(p))
	}
	file, err := f.root.Open(p)
	if err != nil {
		return nil, nil, err
	}
	return file, info, nil
}

// Mkdir creates a folder, and any missing folders above it.
func (f *Folder) Mkdir(name string) error {
	p, err := resolveEntry(name)
	if err != nil {
		return err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if _, err := f.root.Lstat(p); err == nil {
		return existsError(p)
	}
	return f.root.MkdirAll(p, dirMode)
}

// Move renames or moves a file or folder. It never replaces anything.
func (f *Folder) Move(from, to string) error {
	src, err := resolveEntry(from)
	if err != nil {
		return err
	}
	dst, err := resolveEntry(to)
	if err != nil {
		return err
	}
	if src == dst {
		return nil
	}
	if strings.HasPrefix(dst, src+"/") {
		return fmt.Errorf("%w: a folder can't be moved into itself", fs.ErrInvalid)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	srcInfo, err := f.root.Lstat(src)
	if err != nil {
		return err
	}
	// On a case-insensitive disk "a" and "A" are the same file, which may be renamed.
	if dstInfo, err := f.root.Lstat(dst); err == nil && !os.SameFile(srcInfo, dstInfo) {
		return existsError(dst)
	}
	return f.root.Rename(src, dst)
}

// Remove deletes a file, or a folder and everything in it.
func (f *Folder) Remove(name string) error {
	p, err := resolveEntry(name)
	if err != nil {
		return err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if _, err := f.root.Lstat(p); err != nil {
		return err
	}
	return f.removeLocked(p)
}

func (f *Folder) removeLocked(p string) error {
	before, err := f.sizeOf(p)
	if err != nil {
		return err
	}
	err = f.root.RemoveAll(p)
	after := int64(0)
	if err != nil {
		after, _ = f.sizeOf(p)
	}
	f.used -= before - after
	return err
}

// WriteChunk writes part of a file. A file only appears, or replaces the one at
// its path, once all total bytes have arrived, so the VM never sees half a file.
// Chunks are sent in order; one that failed can be sent again. It returns how many
// bytes have arrived.
func (f *Folder) WriteChunk(name, uploadID string, offset, total int64, r io.Reader) (int64, error) {
	dst, err := resolveEntry(name)
	if err != nil {
		return 0, err
	}
	if !uploadIDRegexp.MatchString(uploadID) {
		return 0, fmt.Errorf("%w: invalid upload ID", fs.ErrInvalid)
	}
	if offset < 0 || total < offset {
		return 0, fmt.Errorf("%w: invalid offset or total size", fs.ErrInvalid)
	}
	staged := path.Join(uploadsDir, uploadID)

	if err := f.beginChunk(dst, staged, uploadID, offset, total); err != nil {
		return 0, err
	}
	defer func() {
		f.mu.Lock()
		delete(f.uploading, uploadID)
		f.mu.Unlock()
	}()

	file, err := f.openFile(staged, os.O_WRONLY|os.O_CREATE)
	if err != nil {
		return 0, err
	}
	defer file.Close()
	if err := file.truncate(offset); err != nil {
		return 0, err
	}
	if _, err := file.Seek(offset, io.SeekStart); err != nil {
		return 0, err
	}
	// one byte more than expected is enough to notice a body that is too long
	n, err := io.Copy(file, io.LimitReader(r, total-offset+1))
	received := offset + n
	if err != nil {
		return received, err
	}
	if received > total {
		f.mu.Lock()
		defer f.mu.Unlock()
		return 0, errors.Join(fmt.Errorf("%w: more data than the total size", fs.ErrInvalid), f.removeLocked(staged))
	}
	if received < total {
		return received, nil
	}
	return received, f.commit(staged, dst)
}

func (f *Folder) beginChunk(dst, staged, uploadID string, offset, total int64) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.uploading[uploadID] {
		return fmt.Errorf("%w: another part of this upload is still being written", fs.ErrExist)
	}
	if info, err := f.root.Lstat(dst); err == nil && !info.Mode().IsRegular() {
		return fmt.Errorf("%w: there is a folder with this name", fs.ErrExist)
	}
	if offset == 0 {
		f.removeAbandonedLocked()
	}
	have := int64(0)
	if info, err := f.root.Lstat(staged); err == nil {
		have = info.Size()
	}
	if offset > have {
		return fmt.Errorf("%w: only %d bytes of this upload have arrived; start it again", fs.ErrExist, have)
	}
	if total-have > f.settings.MaxBytes-f.used {
		return ErrFull
	}
	f.uploading[uploadID] = true
	return nil
}

func (f *Folder) commit(staged, dst string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if err := f.root.MkdirAll(path.Dir(dst), dirMode); err != nil {
		return err
	}
	replaced := int64(0)
	if info, err := f.root.Lstat(dst); err == nil {
		if !info.Mode().IsRegular() {
			return existsError(dst)
		}
		replaced = info.Size()
	}
	if err := f.root.Rename(staged, dst); err != nil {
		return err
	}
	f.used -= replaced
	return nil
}

func (f *Folder) removeAbandonedLocked() {
	entries, err := fs.ReadDir(f.root.FS(), uploadsDir)
	if err != nil {
		return
	}
	for _, entry := range entries {
		info, err := entry.Info()
		if err == nil && !f.uploading[entry.Name()] && time.Since(info.ModTime()) > abandonedAfter {
			f.removeLocked(path.Join(uploadsDir, entry.Name()))
		}
	}
}

func existsError(p string) error {
	return fmt.Errorf("%w: %s", fs.ErrExist, path.Base(p))
}

// openFile opens a path below root. Every file the package writes goes through
// here, which is what keeps modes and the size limit right.
func (f *Folder) openFile(p string, flag int) (*countedFile, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	before := int64(0)
	if info, err := f.root.Lstat(p); err == nil {
		if !info.IsDir() && !info.Mode().IsRegular() {
			return nil, fs.ErrPermission
		}
		if flag&os.O_TRUNC != 0 && info.Mode().IsRegular() {
			before = info.Size()
		}
	}
	file, err := f.root.OpenFile(p, flag, fileMode)
	if err != nil {
		return nil, err
	}
	f.used -= before
	return &countedFile{file: file, folder: f}, nil
}

// countedFile keeps its folder's usage up to date and within the limit. It must
// not embed *os.File: io.Copy would find ReadFrom and skip Write.
type countedFile struct {
	file   *os.File
	folder *Folder
}

func (c *countedFile) Read(p []byte) (int, error)                { return c.file.Read(p) }
func (c *countedFile) Seek(off int64, whence int) (int64, error) { return c.file.Seek(off, whence) }
func (c *countedFile) Close() error                              { return c.file.Close() }

func (c *countedFile) Stat() (fs.FileInfo, error) {
	info, err := c.file.Stat()
	return opaqueInfo{info}, err
}

func (c *countedFile) Readdir(count int) ([]fs.FileInfo, error) {
	entries, err := c.file.Readdir(count)
	entries = plainEntries(entries)
	for i, e := range entries {
		entries[i] = opaqueInfo{e}
	}
	return entries, err
}

func (c *countedFile) Write(p []byte) (int, error) {
	f := c.folder
	f.mu.Lock()
	defer f.mu.Unlock()
	info, err := c.file.Stat()
	if err != nil {
		return 0, err
	}
	// The file was deleted or replaced since it was opened. More data would use disk
	// space that belongs to no file and is never given back to the folder.
	if st, ok := info.Sys().(*syscall.Stat_t); ok && st.Nlink == 0 {
		return 0, fmt.Errorf("the file was deleted while it was being written: %w", fs.ErrNotExist)
	}
	pos, err := c.file.Seek(0, io.SeekCurrent)
	if err != nil {
		return 0, err
	}
	if grows := pos + int64(len(p)) - info.Size(); grows > 0 && grows > f.settings.MaxBytes-f.used {
		return 0, ErrFull
	}
	n, err := c.file.Write(p)
	f.used += max(0, pos+int64(n)-info.Size())
	if errors.Is(err, syscall.ENOSPC) {
		err = fmt.Errorf("the machine's disk is full: %w", err)
	}
	return n, err
}

func (c *countedFile) truncate(size int64) error {
	c.folder.mu.Lock()
	defer c.folder.mu.Unlock()
	info, err := c.file.Stat()
	if err != nil {
		return err
	}
	if err := c.file.Truncate(size); err != nil {
		return err
	}
	c.folder.used += size - info.Size()
	return nil
}
