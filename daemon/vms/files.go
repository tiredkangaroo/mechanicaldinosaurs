package vms

import (
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"os"
	"path/filepath"
)

// removeVMFiles removes the files that createVM made for a VM: its disk, and the copy
// of its XML. Files that are already gone are fine, so a VM that lost its disk can
// still be deleted. The XML is only kept for debugging, so failing to remove it is
// only logged.
func removeVMFiles(dataDir, name string) error {
	if err := removeIfExists(filepath.Join(dataDir, name+".xml")); err != nil {
		slog.Error("remove the xml of a deleted vm", "name", name, "error", err)
	}
	if err := removeIfExists(filepath.Join(dataDir, "disks", name+".qcow2")); err != nil {
		return fmt.Errorf("the vm was deleted, but not its disk: %w", err)
	}
	return nil
}

func removeIfExists(path string) error {
	if err := os.Remove(path); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	return nil
}
