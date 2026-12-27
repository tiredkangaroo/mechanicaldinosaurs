package services

import (
	"context"
	"errors"
	"fmt"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

// fakeSystemd answers systemctl and the like the way systemd does, for the files in two folders.
type fakeSystemd struct {
	dir, packaged string
	active        map[string]string // name -> ActiveState, "inactive" if missing
	enabled       map[string]bool
	loaded        map[string]string // name -> the content systemd has read
	calls         []string
	stopHangs     bool
}

func newFake(t *testing.T) (*Manager, *fakeSystemd) {
	t.Helper()
	fake := &fakeSystemd{dir: t.TempDir(), packaged: t.TempDir(), active: map[string]string{}, enabled: map[string]bool{}}
	m := &Manager{dir: fake.dir, packaged: []string{fake.packaged}, run: fake.run, self: "md.service", ready: func() bool { return true }}
	fake.write(t, fake.dir, "md.service", "[Service]\nExecStart=/md\n[Install]\n")
	fake.write(t, fake.dir, "my-app.service", "[Unit]\nDescription=My app\n[Service]\nExecStart=/app\n[Install]\n")
	fake.write(t, fake.packaged, "ssh.service", "[Unit]\nDescription=SSH\n[Service]\nExecStart=/sshd\n[Install]\n")
	fake.write(t, fake.packaged, "getty@.service", "[Service]\nExecStart=/getty\n")
	fake.active["md.service"], fake.active["ssh.service"], fake.active["getty@tty1.service"] = "active", "active", "active"
	fake.reload()
	return m, fake
}

func (f *fakeSystemd) write(t *testing.T, dir, name, content string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, name), []byte(content), 0o640); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(filepath.Join(dir, name), 0o640); err != nil {
		t.Fatal(err)
	}
}

func (f *fakeSystemd) path(name string) string {
	for _, dir := range []string{f.dir, f.packaged} {
		for _, file := range []string{name, templateOf(name)} {
			if _, err := os.Stat(filepath.Join(dir, file)); err == nil {
				return filepath.Join(dir, file)
			}
		}
	}
	return ""
}

func templateOf(name string) string {
	if before, _, ok := strings.Cut(name, "@"); ok {
		return before + "@.service"
	}
	return name
}

func (f *fakeSystemd) reload() {
	f.loaded = map[string]string{}
	for _, dir := range []string{f.packaged, f.dir} {
		entries, _ := os.ReadDir(dir)
		for _, entry := range entries {
			content, _ := os.ReadFile(filepath.Join(dir, entry.Name()))
			f.loaded[entry.Name()] = string(content)
		}
	}
}

func (f *fakeSystemd) run(ctx context.Context, name string, args ...string) (string, string, error) {
	args = slices.DeleteFunc(slices.Clone(args), func(arg string) bool {
		return arg == "--no-pager" || arg == "--no-ask-password" || arg == "--"
	})
	f.calls = append(f.calls, name+" "+strings.Join(args, " "))
	switch name {
	case "journalctl":
		return "2026-12-27T16:38:44+0000 box app[1]: one\n2026-12-27T16:38:45+0000 box app[1]: two\n", "", nil
	case "systemd-analyze":
		path := args[len(args)-1]
		content, _ := os.ReadFile(path)
		problems := "other.service: not about this one\n"
		if strings.Contains(string(content), "Bogus=") {
			problems += path + ":3: Unknown key name 'Bogus' in section 'Service', ignoring.\n"
		}
		if !strings.Contains(string(content), "ExecStart=") {
			problems += filepath.Base(path) + ": Service has no ExecStart=. Refusing.\n"
		}
		return "", problems, errors.New("exit status 1")
	}
	unit := args[len(args)-1]
	switch args[0] {
	case "list-unit-files":
		return "getty@.service enabled enabled\nmd.service enabled enabled\nmy-app.service disabled enabled\nssh.service enabled enabled\nsshd.service alias -\n", "", nil
	case "list-units":
		return "getty@tty1.service loaded active running Getty\ngone.service not-found inactive dead gone.service\nssh.service loaded active running SSH\n", "", nil
	case "show":
		var out strings.Builder
		for _, name := range args[2:] {
			if name == "sshd.service" {
				name = "ssh.service"
			}
			content, ok := f.loaded[templateOf(name)]
			load, fragment := "loaded", f.path(name)
			if !ok {
				load, fragment = "not-found", ""
			} else if !strings.Contains(content, "ExecStart=") {
				load = "bad-setting"
			}
			active := f.active[name]
			if active == "" {
				active = "inactive"
			}
			fmt.Fprintf(&out, "Id=%s\nDescription=%s\nLoadState=%s\nActiveState=%s\nSubState=x\nUnitFileState=%s\nFragmentPath=%s\n"+
				"MainPID=42\nMemoryCurrent=[not set]\nNRestarts=3\nStateChangeTimestamp=Sun 2026-12-27 16:38:44 UTC\nDropInPaths=\n\n",
				name, "A = b", load, active, map[bool]string{true: "enabled", false: "disabled"}[f.enabled[name]], fragment)
		}
		return out.String(), "", nil
	case "daemon-reload":
		f.reload()
	case "start", "restart":
		if strings.Contains(f.loaded[unit], "ExecStart=/missing") {
			f.active[unit] = "failed"
			return "", "Job for " + unit + " failed.\n", errors.New("exit status 1")
		}
		f.active[unit] = "active"
	case "stop":
		if f.stopHangs {
			return "", "", context.DeadlineExceeded
		}
		f.active[unit] = "inactive"
	case "enable", "disable":
		f.enabled[unit] = args[0] == "enable"
	}
	return "", "", nil
}

func status(err error) int {
	var response server.ErrorResponse
	if errors.As(err, &response) {
		return response.Status
	}
	return 0
}

func TestList(t *testing.T) {
	m, _ := newFake(t)
	list, err := m.List(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	got := map[string]string{}
	for _, service := range list {
		got[service.Name] = service.Origin + " " + service.Active
		if service.Description != "A = b" || service.Daemon != (service.Name == "md.service") {
			t.Errorf("got %+v", service)
		}
	}
	want := map[string]string{
		"md.service": "custom active", "my-app.service": "custom inactive", "ssh.service": "packaged active",
		"getty@tty1.service": "generated active",
	}
	if fmt.Sprint(got) != fmt.Sprint(want) || len(list) != len(want) {
		t.Errorf("got %v, want %v", got, want)
	}
}

func TestNames(t *testing.T) {
	m, fake := newFake(t)
	for _, name := range []string{"", ".service", "app", "../x.service", "a/b.service", "*.service", "--now.service", "a b.service", "a.timer", strings.Repeat("a", 250) + ".service"} {
		_, getErr := m.Get(context.Background(), name)
		_, saveErr := m.Save(server.SaveServiceReq{Name: name, Content: "[Service]\nExecStart=/x"})
		_, actErr := m.Act(name, "start")
		_, logsErr := m.Logs(context.Background(), name, 5)
		for _, err := range []error{getErr, saveErr, actErr, logsErr, m.Delete(name)} {
			if status(err) != http.StatusBadRequest {
				t.Errorf("%q: got %v", name, err)
			}
		}
	}
	if len(fake.calls) != 0 {
		t.Errorf("ran %v", fake.calls)
	}
	for _, name := range []string{"md-proxy.service", "a_b.c.service", `dev-disk\x2d1.service`, "getty@tty1.service"} {
		if err := checkName(name); err != nil {
			t.Error(err)
		}
	}
}

func TestCreateAndDelete(t *testing.T) {
	m, fake := newFake(t)
	details, err := m.Save(server.SaveServiceReq{Name: "new-app.service", Content: "[Service]\r\nExecStart=/x\r\nBogus=1"})
	if err != nil {
		t.Fatal(err)
	}
	if details.Content != "[Service]\nExecStart=/x\nBogus=1\n" || details.Origin != server.ServiceCustom || !details.Editable ||
		details.PID != 42 || details.Memory != 0 || details.Restarts != 3 || details.Since != 1798389524 {
		t.Errorf("got %+v", details)
	}
	if !slices.Equal(details.Warnings, []string{"Line 3: Unknown key name 'Bogus' in section 'Service', ignoring."}) {
		t.Errorf("got %q", details.Warnings)
	}
	if info, _ := os.Stat(filepath.Join(fake.dir, "new-app.service")); info.Mode().Perm() != 0o644 {
		t.Errorf("got mode %v", info.Mode())
	}
	for _, name := range []string{"new-app.service", "ssh.service"} {
		if _, err := m.Save(server.SaveServiceReq{Name: name, Content: "[Service]\nExecStart=/y"}); status(err) != http.StatusConflict {
			t.Errorf("%s: got %v", name, err)
		}
	}

	if _, err := m.Act("new-app.service", "start"); err != nil {
		t.Fatal(err)
	}
	fake.stopHangs = true
	if err := m.Delete("new-app.service"); status(err) != http.StatusConflict || !fileExists(fake.dir, "new-app.service") {
		t.Errorf("deleted a service that is still stopping: %v", err)
	}
	fake.stopHangs = false
	fake.calls = nil
	if err := m.Delete("new-app.service"); err != nil {
		t.Fatal(err)
	}
	if fileExists(fake.dir, "new-app.service") || !strings.Contains(strings.Join(fake.calls, "\n"), "stop new-app.service\nsystemctl disable new-app.service\nsystemctl daemon-reload") {
		t.Errorf("ran %q", fake.calls)
	}
	if err := m.Delete("new-app.service"); status(err) != http.StatusNotFound {
		t.Errorf("got %v", err)
	}
}

func fileExists(dir, name string) bool {
	_, err := os.Stat(filepath.Join(dir, name))
	return !errors.Is(err, fs.ErrNotExist)
}

func TestFileThatSystemdRefusesIsPutBack(t *testing.T) {
	m, fake := newFake(t)
	before, err := m.Get(context.Background(), "my-app.service")
	if err != nil {
		t.Fatal(err)
	}
	_, err = m.Save(server.SaveServiceReq{Name: "my-app.service", Content: "[Service]\nExecStar=/app", Revision: before.Revision})
	if status(err) != http.StatusUnprocessableEntity || !strings.Contains(err.Error(), "Service has no ExecStart=") {
		t.Errorf("got %v", err)
	}
	after, _ := m.Get(context.Background(), "my-app.service")
	if after.Content != before.Content || after.Load != "loaded" || fake.loaded["my-app.service"] != before.Content {
		t.Errorf("got %+v", after)
	}
	if _, err = m.Save(server.SaveServiceReq{Name: "bad.service", Content: "[Service]"}); err == nil || fileExists(fake.dir, "bad.service") {
		t.Errorf("a new file that systemd refused is still there: %v", err)
	}
	if entries, _ := os.ReadDir(fake.dir); len(entries) != 2 {
		t.Errorf("got %v", entries)
	}
}

func TestSaveChecks(t *testing.T) {
	m, fake := newFake(t)
	current, _ := m.Get(context.Background(), "my-app.service")
	good := "[Service]\nExecStart=/b"
	for _, test := range []struct {
		req  server.SaveServiceReq
		want int
	}{
		{server.SaveServiceReq{Name: "my-app.service", Content: good, Revision: "old"}, http.StatusConflict},
		{server.SaveServiceReq{Name: "my-app.service", Content: " \n", Revision: current.Revision}, http.StatusBadRequest},
		{server.SaveServiceReq{Name: "my-app.service", Content: good + "\x00", Revision: current.Revision}, http.StatusBadRequest},
		{server.SaveServiceReq{Name: "my-app.service", Content: strings.Repeat("#", maxContent+1), Revision: current.Revision}, http.StatusRequestEntityTooLarge},
		{server.SaveServiceReq{Name: "none.service", Content: good, Revision: "x"}, http.StatusNotFound},
		{server.SaveServiceReq{Name: "tpl@.service", Content: good}, http.StatusBadRequest},
		{server.SaveServiceReq{Name: "getty@tty1.service", Content: good, Revision: "x"}, http.StatusConflict},
	} {
		if _, err := m.Save(test.req); status(err) != test.want {
			t.Errorf("%s: got %v, want status %d", test.req.Name, err, test.want)
		}
	}
	if _, err := m.Save(server.SaveServiceReq{Name: "my-app.service", Content: good, Revision: current.Revision}); err != nil {
		t.Fatal(err)
	}
	if info, _ := os.Stat(filepath.Join(fake.dir, "my-app.service")); info.Mode().Perm() != 0o640 {
		t.Errorf("the file became readable for others: %v", info.Mode())
	}
}

func TestPackagedServiceIsCopiedAndReverted(t *testing.T) {
	m, fake := newFake(t)
	original, _ := m.Get(context.Background(), "ssh.service")
	if err := m.Delete("ssh.service"); status(err) != http.StatusConflict {
		t.Errorf("got %v", err)
	}
	changed, err := m.Save(server.SaveServiceReq{Name: "ssh.service", Content: "[Service]\nExecStart=/mine", Revision: original.Revision})
	if err != nil {
		t.Fatal(err)
	}
	if changed.Origin != server.ServiceModified || changed.Path != filepath.Join(fake.dir, "ssh.service") {
		t.Errorf("got %+v", changed)
	}
	if err := m.Delete("ssh.service"); err != nil {
		t.Fatal(err)
	}
	reverted, _ := m.Get(context.Background(), "ssh.service")
	if reverted.Content != original.Content || reverted.Origin != server.ServicePackaged || reverted.Active != "active" {
		t.Errorf("got %+v", reverted)
	}
}

func TestLinksAreLeftAlone(t *testing.T) {
	m, fake := newFake(t)
	elsewhere := filepath.Join(t.TempDir(), "x")
	if err := os.WriteFile(elsewhere, []byte("[Service]\nExecStart=/x\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(elsewhere, filepath.Join(fake.dir, "linked.service")); err != nil {
		t.Fatal(err)
	}
	fake.reload()
	linked, err := m.Get(context.Background(), "linked.service")
	if err != nil || linked.Editable {
		t.Fatalf("got %+v, %v", linked, err)
	}
	if _, err := m.Save(server.SaveServiceReq{Name: "linked.service", Content: "[Service]\nExecStart=/y", Revision: linked.Revision}); status(err) != http.StatusConflict {
		t.Errorf("got %v", err)
	}
	if err := m.Delete("linked.service"); status(err) != http.StatusConflict {
		t.Errorf("got %v", err)
	}
}

func TestActions(t *testing.T) {
	m, fake := newFake(t)
	for _, step := range []struct {
		action, active, enabled string
	}{
		{"start", "active", "disabled"}, {"enable", "active", "enabled"}, {"restart", "active", "enabled"},
		{"stop", "inactive", "enabled"}, {"disable", "inactive", "disabled"},
	} {
		got, err := m.Act("my-app.service", step.action)
		if err != nil || got.Active != step.active || got.Enabled != step.enabled {
			t.Errorf("%s: got %+v, %v", step.action, got, err)
		}
	}
	if _, err := m.Act("my-app.service", "kill"); status(err) != http.StatusBadRequest {
		t.Errorf("got %v", err)
	}
	fake.write(t, fake.dir, "my-app.service", "[Service]\nExecStart=/missing\n")
	fake.reload()
	if _, err := m.Act("my-app.service", "start"); status(err) != http.StatusUnprocessableEntity || err.Error() != "Job for my-app.service failed." {
		t.Errorf("got %v", err)
	}
}

func TestDaemonCannotCutItselfOff(t *testing.T) {
	m, fake := newFake(t)
	for _, action := range []string{"stop", "disable"} {
		if _, err := m.Act("md.service", action); status(err) != http.StatusConflict {
			t.Errorf("%s: got %v", action, err)
		}
	}
	if err := m.Delete("md.service"); status(err) != http.StatusConflict {
		t.Errorf("got %v", err)
	}
	fake.calls = nil
	if _, err := m.Act("md.service", "restart"); err != nil || !slices.Contains(fake.calls, "systemctl --no-block restart md.service") {
		t.Errorf("ran %q", fake.calls)
	}
}

func TestOwnService(t *testing.T) {
	file := filepath.Join(t.TempDir(), "cgroup")
	for content, want := range map[string]string{
		"0::/system.slice/md.service\n":                  "md.service",
		"0::/user.slice/user-1000.slice/session-3.scope": "",
		"": "",
	} {
		if err := os.WriteFile(file, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
		if got := ownService(file); got != want {
			t.Errorf("%q: got %q", content, got)
		}
	}
}

func TestLogs(t *testing.T) {
	m, fake := newFake(t)
	logs, err := m.Logs(context.Background(), "my-app.service", 1<<30)
	if err != nil || len(logs.Lines) != 2 || !strings.HasSuffix(logs.Lines[1], "two") {
		t.Errorf("got %+v, %v", logs, err)
	}
	if !strings.Contains(fake.calls[0], "--lines=2000 --unit=my-app.service") {
		t.Errorf("ran %q", fake.calls)
	}
}
