// Package services manages the machine's systemd services with systemctl.
package services

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io/fs"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

const (
	maxContent  = 256 << 10
	maxLogLines = 2000
	// systemctl waits until a service has started or stopped, which can take minutes. After
	// this long, the answer is the state it's in by then; systemd carries on regardless.
	jobWait     = 20 * time.Second
	commandWait = 15 * time.Second
)

// Manager reads and changes services. Its fields only differ in tests.
type Manager struct {
	dir      string   // where files are written
	packaged []string // where packages install theirs, the most important folder first
	run      func(ctx context.Context, name string, args ...string) (stdout, stderr string, err error)
	self     string // the service that this daemon runs as, empty if it's none
	ready    func() bool

	mu sync.Mutex // held while files change
}

func New() *Manager {
	return &Manager{
		dir:      "/etc/systemd/system",
		packaged: []string{"/usr/local/lib/systemd/system", "/usr/lib/systemd/system", "/lib/systemd/system"},
		run:      runCommand,
		self:     ownService("/proc/self/cgroup"),
		ready: func() bool {
			_, err := os.Stat("/run/systemd/system") // like sd_booted(3)
			return err == nil
		},
	}
}

func (m *Manager) available() bool { return m.ready() }

func runCommand(ctx context.Context, name string, args ...string) (string, string, error) {
	cmd := exec.CommandContext(ctx, name, args...)
	// timestamps are parsed
	cmd.Env = append(os.Environ(), "LC_ALL=C.UTF-8", "TZ=UTC", "SYSTEMD_COLORS=0")
	var stdout, stderr bytes.Buffer
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	err := cmd.Run()
	if ctx.Err() != nil {
		err = ctx.Err()
	}
	return stdout.String(), stderr.String(), err
}

// ownService finds the service this process is in, from its control group.
func ownService(cgroupFile string) string {
	data, _ := os.ReadFile(cgroupFile)
	for line := range strings.Lines(string(data)) {
		parts := strings.Split(strings.TrimSpace(line), "/")
		if last := parts[len(parts)-1]; strings.HasSuffix(last, ".service") {
			return last
		}
	}
	return ""
}

func fail(status int, format string, args ...any) error {
	return server.ErrorResponse{Status: status, Message: fmt.Sprintf(format, args...)}
}

// systemd's own rules for names. They exclude slashes and the wildcards that systemctl and
// journalctl would expand.
var validName = regexp.MustCompile(`^[A-Za-z0-9:_][A-Za-z0-9:_.@\\-]*\.service$`)

func checkName(name string) error {
	if len(name) > 255 || !validName.MatchString(name) {
		return fail(http.StatusBadRequest, "%q isn't a valid service name", name)
	}
	return nil
}

// systemctl runs a command that should be done quickly.
func (m *Manager) systemctl(ctx context.Context, args ...string) (string, error) {
	ctx, cancel := context.WithTimeout(ctx, commandWait)
	defer cancel()
	stdout, stderr, err := m.run(ctx, "systemctl", append([]string{"--no-pager", "--no-ask-password"}, args...)...)
	if err != nil {
		return stdout, commandError("systemctl", stderr, err)
	}
	return stdout, nil
}

func commandError(command, stderr string, err error) error {
	if message := strings.TrimSpace(stderr); message != "" {
		return fail(http.StatusUnprocessableEntity, "%s", message)
	}
	return fmt.Errorf("%s: %w", command, err)
}

// --- reading ---

var listProperties = []string{"Id", "Description", "LoadState", "ActiveState", "SubState", "UnitFileState", "FragmentPath"}
var detailProperties = append(slices.Clone(listProperties),
	"DropInPaths", "LoadError", "StateChangeTimestamp", "MainPID", "MemoryCurrent", "NRestarts", "Result", "ExecMainStatus")

// show returns the properties of services, in no particular order.
func (m *Manager) show(ctx context.Context, properties []string, names ...string) ([]map[string]string, error) {
	args := append([]string{"show", "--property=" + strings.Join(properties, ","), "--"}, names...)
	output, err := m.systemctl(ctx, args...)
	if err != nil {
		return nil, err
	}
	var units []map[string]string
	for block := range strings.SplitSeq(output, "\n\n") {
		unit := map[string]string{}
		for line := range strings.Lines(block) {
			if key, value, ok := strings.Cut(strings.TrimRight(line, "\n"), "="); ok {
				unit[key] = value
			}
		}
		if unit["Id"] != "" {
			units = append(units, unit)
		}
	}
	return units, nil
}

// List returns every service that is installed or that systemd knows for another reason.
func (m *Manager) List(ctx context.Context) ([]server.Service, error) {
	names := map[string]bool{}
	for _, command := range [][]string{
		{"list-unit-files", "--type=service", "--no-legend", "--plain", "--full"},
		{"list-units", "--all", "--type=service", "--no-legend", "--plain", "--full"},
	} {
		output, err := m.systemctl(ctx, command...)
		if err != nil {
			return nil, err
		}
		for line := range strings.Lines(output) {
			fields := strings.Fields(line)
			// templates (name@.service) only exist as the services made from them
			if len(fields) > 0 && checkName(fields[0]) == nil && !isTemplate(fields[0]) {
				names[fields[0]] = true
			}
		}
	}
	services := []server.Service{}
	if len(names) == 0 {
		return services, nil
	}
	sorted := make([]string, 0, len(names))
	for name := range names {
		sorted = append(sorted, name)
	}
	slices.Sort(sorted)
	units, err := m.show(ctx, listProperties, sorted...)
	if err != nil {
		return nil, err
	}
	seen := map[string]bool{} // aliases are shown as the service they're for
	for _, unit := range units {
		if seen[unit["Id"]] || unit["LoadState"] == "not-found" || !strings.HasSuffix(unit["Id"], ".service") {
			continue
		}
		seen[unit["Id"]] = true
		services = append(services, m.describe(unit))
	}
	return services, nil
}

func isTemplate(name string) bool { return strings.HasSuffix(name, "@.service") }

func (m *Manager) describe(unit map[string]string) server.Service {
	name := unit["Id"]
	return server.Service{
		Name:        name,
		Description: unit["Description"],
		Origin:      m.origin(name, unit["FragmentPath"]),
		Load:        unit["LoadState"],
		Active:      unit["ActiveState"],
		Sub:         unit["SubState"],
		Enabled:     unit["UnitFileState"],
		Daemon:      name == m.self,
	}
}

func (m *Manager) origin(name, path string) string {
	switch {
	// Links are left alone: they mask the service, or its file is kept somewhere else.
	// Services made from a template share its file.
	case path == filepath.Join(m.dir, name) && isRegular(path):
		if m.packagedFile(name) != "" {
			return server.ServiceModified
		}
		return server.ServiceCustom
	case slices.Contains(m.packaged, filepath.Dir(path)) && filepath.Base(path) == name:
		return server.ServicePackaged
	}
	return server.ServiceGenerated
}

func isRegular(path string) bool {
	info, err := os.Lstat(path)
	return err == nil && info.Mode().IsRegular()
}

func (m *Manager) packagedFile(name string) string {
	for _, dir := range m.packaged {
		if path := filepath.Join(dir, name); isRegular(path) {
			return path
		}
	}
	return ""
}

func (m *Manager) Get(ctx context.Context, name string) (*server.ServiceDetails, error) {
	if err := checkName(name); err != nil {
		return nil, err
	}
	if isTemplate(name) {
		return nil, fail(http.StatusBadRequest, "this is a template, not a service")
	}
	units, err := m.show(ctx, detailProperties, name)
	if err != nil {
		return nil, err
	}
	if len(units) == 0 || units[0]["LoadState"] == "not-found" {
		return nil, fail(http.StatusNotFound, "there is no service named %s", name)
	}
	unit := units[0]
	path := unit["FragmentPath"]
	details := &server.ServiceDetails{
		Service:  m.describe(unit),
		Path:     path,
		DropIns:  strings.Fields(unit["DropInPaths"]),
		Warnings: []string{},
		Since:    timestamp(unit["StateChangeTimestamp"]),
		Result:   unit["Result"],
	}
	details.PID, _ = strconv.Atoi(unit["MainPID"])
	details.Restarts, _ = strconv.Atoi(unit["NRestarts"])
	details.ExitCode, _ = strconv.Atoi(unit["ExecMainStatus"])
	if memory, err := strconv.ParseUint(unit["MemoryCurrent"], 10, 64); err == nil && memory != 1<<64-1 {
		details.Memory = memory // otherwise "[not set]", or the highest number in older versions
	}
	details.Editable = details.Origin != server.ServiceGenerated
	if path != "" && path != "/dev/null" {
		content, err := os.ReadFile(path)
		if err != nil && !errors.Is(err, fs.ErrNotExist) { // the file can be gone while the service still runs
			return nil, err
		}
		details.Content = string(content)
		details.Revision = revision(content)
	}
	return details, nil
}

// timestamp reads e.g. "Sun 2026-12-27 16:38:44 UTC".
func timestamp(value string) int64 {
	at, err := time.Parse("Mon 2006-01-02 15:04:05 MST", value)
	if err != nil {
		return 0
	}
	return at.Unix()
}

func revision(content []byte) string {
	sum := sha256.Sum256(content)
	return hex.EncodeToString(sum[:])
}

func (m *Manager) Logs(ctx context.Context, name string, lines int) (*server.ServiceLogs, error) {
	if err := checkName(name); err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(ctx, commandWait)
	defer cancel()
	lines = min(max(lines, 1), maxLogLines)
	stdout, stderr, err := m.run(ctx, "journalctl", "--no-pager", "--quiet", "--output=short-iso",
		"--lines="+strconv.Itoa(lines), "--unit="+name)
	if err != nil {
		return nil, commandError("journalctl", stderr, err)
	}
	logs := &server.ServiceLogs{Lines: []string{}}
	if stdout = strings.TrimRight(stdout, "\n"); stdout != "" {
		logs.Lines = strings.Split(stdout, "\n")
	}
	return logs, nil
}

// --- changing ---

// Changes don't use the context of the request: they have to be finished, or undone, even if
// the console stops waiting.

// Save writes a service's file and has systemd read it. If systemd can't use it, everything
// is put back.
func (m *Manager) Save(req server.SaveServiceReq) (*server.ServiceDetails, error) {
	ctx := context.Background()
	if err := checkName(req.Name); err != nil {
		return nil, err
	}
	content := strings.ReplaceAll(req.Content, "\r\n", "\n")
	switch {
	case strings.TrimSpace(content) == "":
		// systemd takes an empty file as a masked service
		return nil, fail(http.StatusBadRequest, "the file is empty")
	case len(content) > maxContent:
		return nil, fail(http.StatusRequestEntityTooLarge, "the file is larger than %d KiB", maxContent>>10)
	case strings.ContainsRune(content, 0):
		return nil, fail(http.StatusBadRequest, "the file isn't text")
	}
	if !strings.HasSuffix(content, "\n") {
		content += "\n"
	}

	m.mu.Lock()
	defer m.mu.Unlock()
	path := filepath.Join(m.dir, req.Name)
	mode := fs.FileMode(0o644)
	if req.Revision == "" {
		if strings.Contains(req.Name, "@") {
			return nil, fail(http.StatusBadRequest, "templates can't be made here: the name can't have an @")
		}
		_, err := m.Get(ctx, req.Name)
		if _, statErr := os.Lstat(path); err == nil || statErr == nil {
			return nil, fail(http.StatusConflict, "there already is a service named %s", req.Name)
		}
		var response server.ErrorResponse
		if !errors.As(err, &response) || response.Status != http.StatusNotFound {
			return nil, err
		}
	} else {
		current, err := m.Get(ctx, req.Name)
		if err != nil {
			return nil, err
		}
		if !current.Editable || current.Name != req.Name {
			return nil, fail(http.StatusConflict, "the file of %s can't be changed", req.Name)
		}
		if current.Revision != req.Revision {
			return nil, fail(http.StatusConflict, "the file was changed by someone else in the meantime. Reload the page to see the new version")
		}
		// the original may not be readable by everyone, because it has secrets in it
		if info, err := os.Stat(current.Path); err == nil {
			mode = info.Mode().Perm()
		}
	}

	previous, err := os.ReadFile(path)
	existed := err == nil
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return nil, err
	}
	if err := writeFile(path, []byte(content), mode); err != nil {
		return nil, writeError(err)
	}
	undo := func(cause error) error {
		var err error
		if existed {
			err = writeFile(path, previous, mode)
		} else {
			err = os.Remove(path)
		}
		if err == nil {
			_, err = m.systemctl(ctx, "daemon-reload")
		}
		if err != nil {
			return fmt.Errorf("%w. The file could not be put back either: %w", cause, err)
		}
		return cause
	}
	if _, err := m.systemctl(ctx, "daemon-reload"); err != nil {
		return nil, undo(err)
	}
	units, err := m.show(ctx, detailProperties, req.Name)
	if err != nil {
		return nil, undo(err)
	}
	warnings := m.verify(ctx, path)
	if len(units) == 0 || units[0]["LoadState"] != "loaded" {
		problem := strings.Join(warnings, "\n")
		if problem == "" && len(units) > 0 {
			problem = loadError(units[0]["LoadError"])
		}
		return nil, undo(fail(http.StatusUnprocessableEntity, "nothing was saved, because systemd can't use this file.\n%s", problem))
	}
	details, err := m.Get(ctx, req.Name)
	if err != nil {
		return nil, err
	}
	details.Warnings = warnings
	return details, nil
}

// loadError reads e.g. `org.freedesktop.systemd1.BadUnitSetting "Unit has a bad setting."`.
func loadError(value string) string {
	_, message, ok := strings.Cut(value, " ")
	if !ok {
		return value
	}
	return strings.Trim(message, `"`)
}

// verify returns what systemd has to say about a file, without what it says about others.
func (m *Manager) verify(ctx context.Context, path string) []string {
	ctx, cancel := context.WithTimeout(ctx, commandWait)
	defer cancel()
	name := filepath.Base(path)
	// it exits with an error if there are any; if it isn't installed there is no output
	_, stderr, _ := m.run(ctx, "systemd-analyze", "verify", "--man=no", path)
	warnings := []string{}
	for line := range strings.Lines(stderr) {
		line = strings.TrimSpace(line)
		if !strings.HasPrefix(line, path+":") && !strings.HasPrefix(line, name+":") {
			continue
		}
		line = strings.TrimPrefix(line, path+":") // leaves "<line number>: <problem>"
		line = strings.TrimSpace(strings.TrimPrefix(line, name+":"))
		if number, problem, ok := strings.Cut(line, ":"); ok {
			if _, err := strconv.Atoi(number); err == nil {
				line = "Line " + number + ":" + problem
			}
		}
		if !slices.Contains(warnings, line) {
			warnings = append(warnings, line)
		}
	}
	return warnings
}

// writeFile replaces a file at once, so that systemd never reads half of it.
func writeFile(path string, content []byte, mode fs.FileMode) error {
	tmp, err := os.CreateTemp(filepath.Dir(path), ".md-*.tmp")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name()) // fails once it's renamed
	_, err = tmp.Write(content)
	if err == nil {
		err = tmp.Chmod(mode)
	}
	if err == nil {
		err = tmp.Sync()
	}
	if closeErr := tmp.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	return os.Rename(tmp.Name(), path)
}

func writeError(err error) error {
	if errors.Is(err, fs.ErrPermission) {
		return fail(http.StatusForbidden, "the daemon has to run as root to change services")
	}
	return err
}

// Delete stops a service and removes its file. If that replaced the file of a package, the
// service goes back to that one instead, and keeps running.
func (m *Manager) Delete(name string) error {
	ctx := context.Background()
	m.mu.Lock()
	defer m.mu.Unlock()
	service, err := m.Get(ctx, name)
	if err != nil {
		return err
	}
	switch {
	case service.Name != name || (service.Origin != server.ServiceCustom && service.Origin != server.ServiceModified):
		return fail(http.StatusConflict, "this service can't be deleted, because its file isn't in %s", m.dir)
	case service.Origin == server.ServiceCustom && service.Daemon:
		return errDaemon("deleted")
	}
	if service.Origin == server.ServiceCustom {
		finished, err := m.job(ctx, "stop", name)
		if err != nil {
			return err
		}
		if !finished {
			return fail(http.StatusConflict, "the service is still stopping. Delete it once it has stopped")
		}
		if _, err := m.systemctl(ctx, "disable", "--", name); err != nil {
			return err
		}
	}
	if err := os.Remove(filepath.Join(m.dir, name)); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return writeError(err)
	}
	if _, err := m.systemctl(ctx, "daemon-reload"); err != nil {
		return err
	}
	if service.Origin == server.ServiceCustom {
		// systemd would go on listing it if it had failed. It's an error if it hadn't.
		_, _ = m.systemctl(ctx, "reset-failed", "--", name)
	}
	return nil
}

func errDaemon(what string) error {
	return fail(http.StatusConflict, "this is the daemon that the console reaches this machine through, so it can't be %s from here", what)
}

// Act starts, stops, restarts, enables or disables a service, and returns its new state.
func (m *Manager) Act(name, action string) (*server.ServiceDetails, error) {
	ctx := context.Background()
	service, err := m.Get(ctx, name)
	if err != nil {
		return nil, err
	}
	switch action {
	case server.ServiceStart, server.ServiceStop, server.ServiceRestart:
		if service.Daemon && action == server.ServiceStop {
			return nil, errDaemon("stopped")
		}
		if service.Daemon {
			// it would stop this process before there is an answer
			_, err = m.systemctl(ctx, "--no-block", action, "--", name)
		} else {
			_, err = m.job(ctx, action, name)
		}
	case server.ServiceEnable:
		_, err = m.systemctl(ctx, action, "--", name)
	case server.ServiceDisable:
		if service.Daemon {
			return nil, errDaemon("disabled")
		}
		_, err = m.systemctl(ctx, action, "--", name)
	default:
		return nil, fail(http.StatusBadRequest, "unknown action %q", action)
	}
	if err != nil {
		return nil, err
	}
	return m.Get(ctx, name)
}

// job starts or stops a service and waits until that is done, but not forever.
func (m *Manager) job(ctx context.Context, action, name string) (finished bool, err error) {
	ctx, cancel := context.WithTimeout(ctx, jobWait)
	defer cancel()
	_, stderr, err := m.run(ctx, "systemctl", "--no-pager", "--no-ask-password", action, "--", name)
	if errors.Is(err, context.DeadlineExceeded) {
		return false, nil
	}
	if err != nil {
		return false, commandError("systemctl", stderr, err)
	}
	return true, nil
}
