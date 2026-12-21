package main

import (
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"time"
)

// isoDownloadClient bounds connecting and waiting for headers, but not the body:
// ISOs are large and can take a long time to download.
var isoDownloadClient = &http.Client{
	Transport: &http.Transport{
		Proxy:                 http.ProxyFromEnvironment,
		DialContext:           (&net.Dialer{Timeout: 30 * time.Second, KeepAlive: 30 * time.Second}).DialContext,
		TLSHandshakeTimeout:   15 * time.Second,
		ResponseHeaderTimeout: 60 * time.Second,
	},
}

// createISOTempFile creates the temporary file an ISO is downloaded into, in
// the same directory as fn so it can be renamed into place.
func createISOTempFile(fn string) (*os.File, error) {
	return os.CreateTemp(filepath.Dir(fn), ".iso-download-*.part")
}

// saveISO copies body into tmp, closes both, and renames tmp to fn only once
// the copy succeeds, so a failed download never leaves a partial or stale ISO
// at fn. On failure tmp is removed and the error is logged.
func saveISO(body io.ReadCloser, tmp *os.File, fn string) {
	defer body.Close()
	if err := finishISO(body, tmp, fn); err != nil {
		os.Remove(tmp.Name())
		slog.Error("iso download failed", "file", fn, "error", err)
		return
	}
	slog.Info("iso download complete", "file", fn)
}

func finishISO(r io.Reader, tmp *os.File, fn string) error {
	if _, err := io.Copy(tmp, r); err != nil {
		tmp.Close()
		return fmt.Errorf("copying: %w", err)
	}
	if err := tmp.Close(); err != nil {
		return fmt.Errorf("closing temp file: %w", err)
	}
	if err := os.Chmod(tmp.Name(), 0644); err != nil {
		return fmt.Errorf("chmod temp file: %w", err)
	}
	if err := os.Rename(tmp.Name(), fn); err != nil {
		return fmt.Errorf("renaming into place: %w", err)
	}
	return nil
}
