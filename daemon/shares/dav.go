package shares

import (
	"context"
	"io/fs"
	"log/slog"
	"net/http"
	"os"

	"golang.org/x/net/webdav"
)

// davFS is the VM's view of its folder.
type davFS struct{ f *Folder }

func (d davFS) Mkdir(_ context.Context, name string, _ os.FileMode) error {
	p, err := resolveEntry(name)
	if err != nil {
		return err
	}
	d.f.mu.Lock()
	defer d.f.mu.Unlock()
	return d.f.root.Mkdir(p, dirMode)
}

// OpenFile ignores the requested mode: files never get execute permission here.
func (d davFS) OpenFile(_ context.Context, name string, flag int, _ os.FileMode) (webdav.File, error) {
	p, err := resolve(name)
	if err != nil {
		return nil, err
	}
	file, err := d.f.openFile(p, flag)
	if err != nil {
		return nil, err
	}
	return file, nil
}

func (d davFS) RemoveAll(_ context.Context, name string) error {
	p, err := resolveEntry(name)
	if err != nil {
		return err
	}
	d.f.mu.Lock()
	defer d.f.mu.Unlock()
	return d.f.removeLocked(p)
}

func (d davFS) Rename(_ context.Context, oldName, newName string) error {
	return d.f.Move(oldName, newName) // the handler removes the destination first if it may be replaced
}

func (d davFS) Stat(_ context.Context, name string) (os.FileInfo, error) {
	p, err := resolve(name)
	if err != nil {
		return nil, fs.ErrNotExist
	}
	info, err := d.f.root.Lstat(p)
	if err != nil {
		return nil, err
	}
	if !info.IsDir() && !info.Mode().IsRegular() {
		return nil, fs.ErrNotExist
	}
	return opaqueInfo{info}, nil
}

// opaqueInfo gives every file the same content type. Without it, listing a folder
// would open each file and guess from its contents.
type opaqueInfo struct{ fs.FileInfo }

func (opaqueInfo) ContentType(context.Context) (string, error) {
	return "application/octet-stream", nil
}

func newDAVHandler(f *Folder) *webdav.Handler {
	return &webdav.Handler{
		Prefix:     "/" + f.settings.Token,
		FileSystem: davFS{f},
		LockSystem: webdav.NewMemLS(),
		Logger: func(r *http.Request, err error) {
			if err != nil && !os.IsNotExist(err) {
				slog.Debug("shared folder request", "vm", f.VM, "method", r.Method, "error", err)
			}
		},
	}
}
