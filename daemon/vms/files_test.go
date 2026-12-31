package vms

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"testing"
)

func TestRemoveVMFiles(t *testing.T) {
	for _, test := range []struct {
		name  string
		files []string
	}{
		{"disk and xml", []string{"disks/gone.qcow2", "gone.xml"}},
		{"disk already missing", []string{"gone.xml"}},
		{"xml already missing", []string{"disks/gone.qcow2"}},
		{"both already missing", nil},
	} {
		t.Run(test.name, func(t *testing.T) {
			dir := t.TempDir()
			others := []string{"disks/kept.qcow2", "kept.xml", "boot_files/gone.iso"}
			for _, file := range append(others, test.files...) {
				writeTestFile(t, filepath.Join(dir, file))
			}
			if err := removeVMFiles(dir, "gone"); err != nil {
				t.Fatal(err)
			}
			for _, file := range []string{"disks/gone.qcow2", "gone.xml"} {
				if _, err := os.Stat(filepath.Join(dir, file)); !errors.Is(err, fs.ErrNotExist) {
					t.Errorf("%s was not removed (stat: %v)", file, err)
				}
			}
			for _, file := range others {
				if _, err := os.Stat(filepath.Join(dir, file)); err != nil {
					t.Errorf("a file that isn't the VM's was touched: %v", err)
				}
			}
		})
	}
}

func TestRemoveVMFilesReportsDiskLeftBehind(t *testing.T) {
	dir := t.TempDir()
	// a folder with something in it can't be removed, not even by root
	writeTestFile(t, filepath.Join(dir, "disks/stuck.qcow2/file"))
	if err := removeVMFiles(dir, "stuck"); err == nil {
		t.Error("no error, though the disk is still there")
	}
}

func writeTestFile(t *testing.T, path string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte("x"), 0644); err != nil {
		t.Fatal(err)
	}
}
