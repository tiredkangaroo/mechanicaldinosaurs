package main

import (
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

type nopCloser struct {
	io.Reader
	closed bool
}

func (n *nopCloser) Close() error { n.closed = true; return nil }

func TestSaveISOWritesAndReplaces(t *testing.T) {
	dir := t.TempDir()
	fn := filepath.Join(dir, "test.iso")
	// a larger existing file must be fully replaced, not partially overwritten
	if err := os.WriteFile(fn, []byte(strings.Repeat("x", 100)), 0644); err != nil {
		t.Fatal(err)
	}
	body := &nopCloser{Reader: strings.NewReader("new contents")}
	tmp, err := createISOTempFile(fn)
	if err != nil {
		t.Fatal(err)
	}
	saveISO(body, tmp, fn)
	if !body.closed {
		t.Error("body was not closed")
	}
	got, err := os.ReadFile(fn)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != "new contents" {
		t.Errorf("got %q, want %q", got, "new contents")
	}
	assertNoTempFiles(t, dir)
}

type failingReader struct{}

func (failingReader) Read([]byte) (int, error) { return 0, errors.New("connection reset") }

func TestSaveISOFailureLeavesNoFile(t *testing.T) {
	dir := t.TempDir()
	fn := filepath.Join(dir, "test.iso")
	body := &nopCloser{Reader: io.MultiReader(strings.NewReader("partial"), failingReader{})}
	tmp, err := createISOTempFile(fn)
	if err != nil {
		t.Fatal(err)
	}
	saveISO(body, tmp, fn)
	if !body.closed {
		t.Error("body was not closed")
	}
	if _, err := os.Stat(fn); !os.IsNotExist(err) {
		t.Errorf("expected no file at %s after failed download, stat err = %v", fn, err)
	}
	assertNoTempFiles(t, dir)
}

func assertNoTempFiles(t *testing.T, dir string) {
	t.Helper()
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	for _, e := range entries {
		if strings.HasSuffix(e.Name(), ".part") {
			t.Errorf("temp file left behind: %s", e.Name())
		}
	}
}
