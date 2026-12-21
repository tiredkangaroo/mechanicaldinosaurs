// Package vmspec holds input validation and domain XML generation for VMs.
// It has no cgo/libvirt dependency so it can be built and tested on any OS.
package vmspec

import (
	"fmt"
	"net/url"
	"path"
	"path/filepath"
	"regexp"
	"strings"
)

// MaxVMNameLength is the longest VM name accepted.
const MaxVMNameLength = 32

var (
	vmNameRegexp = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9.-]{0,62}$`)
	// a plain file name: no separators, cannot start with a dot.
	fileNameRegexp = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]*$`)
	// OS name / version components for preset ISO downloads.
	isoComponentRegexp = regexp.MustCompile(`^[A-Za-z0-9._-]+$`)
)

const maxFileNameLength = 255

// ValidateVMName checks that name is safe to use as a libvirt domain name and
// as part of a file name.
func ValidateVMName(name string) error {
	if len(name) > MaxVMNameLength || !vmNameRegexp.MatchString(name) {
		return fmt.Errorf("invalid VM name (must start with a letter or digit, contain only letters, digits, '.' and '-', and be at most %d characters)", MaxVMNameLength)
	}
	return nil
}

// ValidateFileName checks that name is a plain file name (no directories,
// no traversal, no leading dot).
func ValidateFileName(name string) error {
	if len(name) == 0 || len(name) > maxFileNameLength || !fileNameRegexp.MatchString(name) || strings.Contains(name, "..") {
		return fmt.Errorf("invalid file name %q (must be a plain file name of letters, digits, '.', '_' and '-')", name)
	}
	return nil
}

// ResolveInDir validates fileName and returns its path inside dir, making
// sure the result cannot escape dir.
func ResolveInDir(dir, fileName string) (string, error) {
	if err := ValidateFileName(fileName); err != nil {
		return "", err
	}
	p := filepath.Join(dir, fileName)
	rel, err := filepath.Rel(dir, p)
	if err != nil || rel != fileName || strings.HasPrefix(rel, "..") || filepath.IsAbs(rel) {
		return "", fmt.Errorf("invalid file name %q", fileName)
	}
	return p, nil
}

// ValidateGraphicsType returns the graphics type to use, defaulting to spice.
func ValidateGraphicsType(t string) (string, error) {
	switch t {
	case "":
		return "spice", nil
	case "spice", "vnc":
		return t, nil
	}
	return "", fmt.Errorf("invalid graphics type: %q (must be 'spice' or 'vnc')", t)
}

// ValidateISOComponent checks an OS name or version used to build a preset
// ISO file name and download URL.
func ValidateISOComponent(field, v string) error {
	if !isoComponentRegexp.MatchString(v) || strings.Contains(v, "..") {
		return fmt.Errorf("invalid %s %q (only letters, digits, '.', '_' and '-' are allowed)", field, v)
	}
	return nil
}

// ValidateDownloadURL parses rawURL and requires an http or https scheme and a host.
func ValidateDownloadURL(rawURL string) (*url.URL, error) {
	u, err := url.Parse(rawURL)
	if err != nil {
		return nil, fmt.Errorf("download URL not parseable")
	}
	if u.Scheme != "http" && u.Scheme != "https" {
		return nil, fmt.Errorf("download URL must use http or https")
	}
	if u.Host == "" {
		return nil, fmt.Errorf("download URL must include a host")
	}
	return u, nil
}

// ISONameFromURL derives a safe ISO file name from a download URL.
func ISONameFromURL(u *url.URL) (string, error) {
	name := path.Base(u.Path)
	if name == "." || name == "/" || name == "" {
		name = "iso-downloaded-from-" + u.Hostname() + ".iso"
	}
	if !strings.HasSuffix(strings.ToLower(name), ".iso") {
		name += ".iso"
	}
	if err := ValidateFileName(name); err != nil {
		return "", fmt.Errorf("cannot derive a safe ISO file name from the URL: %w", err)
	}
	return name, nil
}

// PresetISOName builds the file name for a preset OS download.
func PresetISOName(osName, version string) (string, error) {
	if err := ValidateISOComponent("OS name", osName); err != nil {
		return "", err
	}
	if err := ValidateISOComponent("version", version); err != nil {
		return "", err
	}
	name := fmt.Sprintf("%s-%s.iso", osName, version)
	if err := ValidateFileName(name); err != nil {
		return "", err
	}
	return name, nil
}
