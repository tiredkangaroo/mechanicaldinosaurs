package launch

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unicode"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

// Files added from someone's computer are kept here until the VM has fetched them, the
// same way it fetches URLs. To this machine they are inert data: they are stored under a
// number, without execute permission, in a folder only the daemon's user can enter.

const (
	fileUploading = "uploading"
	fileWaiting   = "waiting"

	maxNameLength = 200 // bytes; the VM may have to put a number in front
	// how long a launch waits for the next part of a file
	uploadTimeout = 30 * time.Minute
)

func (m *Manager) uploadsDir(name string) string { return filepath.Join(m.launchDir(name), "uploads") }

func (m *Manager) uploadPath(name string, index int) string {
	return filepath.Join(m.uploadsDir(name), strconv.Itoa(index))
}

// uploadName makes a file's name one that every system allows.
func uploadName(raw string) (string, error) {
	name := strings.Trim(safeFileName(raw), " ")
	name = strings.TrimRight(name, ". ")
	if name == "" {
		return "", invalid("%q can't be used as a file name", raw)
	}
	if len(name) > maxNameLength {
		return "", invalid("the file name %q is too long", raw)
	}
	return name, nil
}

func safeFileName(name string) string {
	return strings.Map(func(r rune) rune {
		if !unicode.IsPrint(r) || strings.ContainsRune(`<>:"/\|?*`, r) { // what Windows doesn't allow
			return '_'
		}
		return r
	}, strings.ToValidUTF8(name, "_"))
}

// WriteUpload writes the part of a launch's file that starts at offset. Parts are sent in
// order; one that failed can be sent again.
func (m *Manager) WriteUpload(name string, index int, offset int64, r io.Reader) (*server.VMLaunchUploaded, error) {
	l, file, info, err := m.beginUpload(name, index, offset)
	if err != nil {
		return nil, err
	}
	size := info.Size
	if file == nil { // it is complete: the answer to its last part must have got lost
		return &server.VMLaunchUploaded{Name: info.Name, Received: size, Complete: true}, nil
	}

	received, err := writePart(file, offset, size, r)

	m.mu.Lock()
	defer m.mu.Unlock()
	l.writing, l.lastUpload = false, time.Now()
	if errors.Is(err, syscall.ENOSPC) {
		return nil, server.ErrorResponse{Status: http.StatusInsufficientStorage, Message: "the machine's disk is full"}
	}
	if err != nil {
		return nil, err
	}
	if m.launches[name] != l || l.State != statePreparing {
		return nil, server.ErrorResponse{Status: http.StatusConflict, Message: "the launch has ended"}
	}
	if received == size {
		l.Files[index].State = fileWaiting
		if err := m.save(l); err != nil {
			l.Files[index].State = fileUploading
			return nil, err
		}
	}
	return &server.VMLaunchUploaded{Name: info.Name, Received: received, Complete: received == size}, nil
}

// beginUpload opens the file while m.mu is held, so that it can't appear in a folder
// that is being removed. The file is nil if it has arrived already.
func (m *Manager) beginUpload(name string, index int, offset int64) (*record, *os.File, server.VMLaunchFile, error) {
	none := server.VMLaunchFile{}
	conflict := func(format string, args ...any) error {
		return server.ErrorResponse{Status: http.StatusConflict, Message: fmt.Sprintf(format, args...)}
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	l := m.launches[name]
	if l == nil || index < 0 || index >= len(l.Files) || l.Files[index].URL != "" {
		return nil, nil, none, server.ErrorResponse{Status: http.StatusNotFound, Message: "no such launch, or it has no such file"}
	}
	upload := l.Files[index]
	if offset < 0 || offset > upload.Size {
		return nil, nil, none, invalid("the offset is outside the file")
	}
	if upload.State != fileUploading {
		return l, nil, upload, nil
	}
	if l.State != statePreparing {
		return nil, nil, none, conflict("the launch has ended")
	}
	if l.writing {
		return nil, nil, none, conflict("another part is still being written")
	}
	if err := os.MkdirAll(m.uploadsDir(name), 0700); err != nil {
		return nil, nil, none, err
	}
	file, err := os.OpenFile(m.uploadPath(name, index), os.O_WRONLY|os.O_CREATE, 0600)
	if err != nil {
		return nil, nil, none, err
	}
	info, err := file.Stat()
	if err == nil && offset > info.Size() {
		err = conflict("only %d bytes of this file have arrived", info.Size())
	}
	if err != nil {
		file.Close()
		return nil, nil, none, err
	}
	l.writing = true
	return l, file, upload, nil
}

func writePart(file *os.File, offset, size int64, r io.Reader) (int64, error) {
	err := file.Truncate(offset)
	if err == nil {
		_, err = file.Seek(offset, io.SeekStart)
	}
	received := offset
	if err == nil {
		var n int64
		// one byte more than expected is enough to notice a body that is too long
		n, err = io.Copy(file, io.LimitReader(r, size-offset+1))
		received += n
	}
	if err == nil && received > size {
		err = errors.Join(file.Truncate(offset), invalid("more data than the file's size"))
		if e := (server.ErrorResponse{}); errors.As(err, &e) {
			err = e
		}
	}
	return received, errors.Join(err, file.Close())
}

// waitForUploads returns once every file has arrived.
func (m *Manager) waitForUploads(ctx context.Context, l *record) error {
	for {
		m.mu.Lock()
		waiting := uploading(l)
		stalled := !l.writing && time.Since(l.lastUpload) > uploadTimeout
		m.mu.Unlock()
		if !waiting {
			return nil
		}
		if stalled {
			return errors.New("the files were never completely uploaded")
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(min(m.pollInterval, 500*time.Millisecond)):
		}
	}
}

func uploading(l *record) bool {
	for _, f := range l.Files {
		if f.State == fileUploading {
			return true
		}
	}
	return false
}

// removeUploads frees the space of files that no VM will fetch (again).
func (m *Manager) removeUploads(l *record) {
	if err := os.RemoveAll(m.uploadsDir(l.Name)); err != nil {
		slog.Error("removing uploaded files", "launch", l.Name, "error", err)
	}
}

// serveUpload gives a VM one of its own files: GET /launch/<token>/files/<index>.
func (m *Manager) serveUpload(w http.ResponseWriter, r *http.Request, token, number string) {
	index, err := strconv.Atoi(number)
	m.mu.Lock()
	var file *os.File
	if l := m.byToken(token); l != nil && err == nil && index >= 0 && index < len(l.Files) &&
		l.Files[index].URL == "" && l.Files[index].State != fileUploading {
		file, _ = os.Open(m.uploadPath(l.Name, index))
	}
	m.mu.Unlock()
	if file == nil {
		http.NotFound(w, r)
		return
	}
	defer file.Close()
	w.Header().Set("Content-Type", "application/octet-stream")
	http.ServeContent(w, r, "", time.Time{}, file)
}
