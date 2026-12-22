package shares

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/labstack/echo/v4"
	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

func newStore(t *testing.T) (*Store, *Folder, string) {
	t.Helper()
	dir := filepath.Join(t.TempDir(), "shared_folders")
	store, err := OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	folder, err := store.Set("vm1", 1)
	if err != nil {
		t.Fatal(err)
	}
	return store, folder, dir
}

func put(t *testing.T, f *Folder, name, content string) {
	t.Helper()
	if _, err := f.WriteChunk(name, "upload-test", 0, int64(len(content)), strings.NewReader(content)); err != nil {
		t.Fatalf("write %s: %v", name, err)
	}
}

func checkUsage(t *testing.T, f *Folder, want int64) {
	t.Helper()
	used, _ := f.Usage()
	actual, err := f.sizeOf(".")
	if err != nil {
		t.Fatal(err)
	}
	info, _ := f.root.Stat(settingsFile)
	if actual -= info.Size(); used != want || actual != want {
		t.Errorf("used = %d and %d bytes are on disk, want %d", used, actual, want)
	}
}

func guest(t *testing.T, store *Store) *httptest.Server {
	t.Helper()
	g := NewGuestServer(store, nil)
	g.setState("192.168.122.1:6338", nil)
	srv := httptest.NewServer(g)
	t.Cleanup(srv.Close)
	return srv
}

func do(t *testing.T, method, url, body string, headers ...string) (int, string) {
	t.Helper()
	req, err := http.NewRequest(method, url, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	for i := 0; i < len(headers); i += 2 {
		req.Header.Set(headers[i], headers[i+1])
	}
	res, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	data, _ := io.ReadAll(res.Body)
	return res.StatusCode, string(data)
}

func TestPathsCannotLeaveTheFolder(t *testing.T) {
	_, f, dir := newStore(t)
	outside := filepath.Join(filepath.Dir(dir), "secret")
	os.WriteFile(outside, []byte("host file"), 0600)
	put(t, f, "ok.txt", "x")

	for _, name := range []string{
		"..", "../x", "a/../../x", "../../../secret", "../folder.json", "a//b", "./x", "a/./b",
		"a\\b", "a\x00b", "a\nb", strings.Repeat("a", 256), "\xff",
	} {
		if _, err := f.WriteChunk(name, "upload-test", 0, 1, strings.NewReader("x")); !errors.Is(err, fs.ErrInvalid) {
			t.Errorf("WriteChunk(%q) = %v, want invalid", name, err)
		}
		if err := f.Mkdir(name); !errors.Is(err, fs.ErrInvalid) {
			t.Errorf("Mkdir(%q) = %v, want invalid", name, err)
		}
		if err := f.Move("ok.txt", name); !errors.Is(err, fs.ErrInvalid) {
			t.Errorf("Move(ok.txt, %q) = %v, want invalid", name, err)
		}
		if err := f.Remove(name); !errors.Is(err, fs.ErrInvalid) {
			t.Errorf("Remove(%q) = %v, want invalid", name, err)
		}
		if _, _, err := f.Open(name); !errors.Is(err, fs.ErrInvalid) {
			t.Errorf("Open(%q) = %v, want invalid", name, err)
		}
	}
	for _, name := range []string{"", "/"} { // the folder itself
		if err := f.Remove(name); !errors.Is(err, fs.ErrInvalid) {
			t.Errorf("Remove(%q) = %v, want invalid", name, err)
		}
	}
	for _, vm := range []string{"..", "a/b", "", ".x"} {
		if _, err := newStoreSet(t, vm); err == nil {
			t.Errorf("Set(%q) should be refused", vm)
		}
	}
}

func newStoreSet(t *testing.T, vm string) (*Folder, error) {
	store, _, _ := newStore(t)
	return store.Set(vm, 1)
}

func TestLinksPlantedOnTheHostAreNotFollowed(t *testing.T) {
	store, f, dir := newStore(t)
	outside := t.TempDir()
	os.WriteFile(filepath.Join(outside, "secret"), []byte("host file"), 0600)
	files := filepath.Join(dir, "vm1", filesDir)
	for name, target := range map[string]string{"dir": outside, "file": filepath.Join(outside, "secret")} {
		if err := os.Symlink(target, filepath.Join(files, name)); err != nil {
			t.Fatal(err)
		}
	}
	if entries, _ := f.List(""); len(entries) != 0 {
		t.Errorf("links are listed: %v", entries)
	}
	for _, name := range []string{"file", "dir/secret"} {
		if _, _, err := f.Open(name); err == nil {
			t.Errorf("Open(%q) followed a link out of the folder", name)
		}
	}
	base := guest(t, store).URL + "/" + f.settings.Token
	for _, name := range []string{"file", "dir/secret"} {
		if status, body := do(t, "GET", base+"/"+name, ""); status < 400 || strings.Contains(body, "host file") {
			t.Errorf("GET %s = %d %q", name, status, body)
		}
		do(t, "PUT", base+"/"+name, "changed")
	}
	if data, _ := os.ReadFile(filepath.Join(outside, "secret")); string(data) != "host file" {
		t.Errorf("a file outside the folder was changed to %q", data)
	}
}

// Nothing in a shared folder may be runnable on the host, whichever side wrote it.
func TestNothingIsExecutableOnTheHost(t *testing.T) {
	store, f, dir := newStore(t)
	put(t, f, "tools/run.sh", "#!/bin/sh\necho no\n")
	base := guest(t, store).URL + "/" + f.settings.Token
	do(t, "MKCOL", base+"/bin", "")
	if status, _ := do(t, "PUT", base+"/bin/tool", "\x7fELF"); status != 201 {
		t.Fatalf("PUT = %d", status)
	}
	do(t, "COPY", base+"/bin", "", "Destination", base+"/copy")
	// what clients such as Apache's send to mark a file executable
	do(t, "PROPPATCH", base+"/bin/tool", `<?xml version="1.0"?><D:propertyupdate xmlns:D="DAV:"><D:set><D:prop>`+
		`<A:executable xmlns:A="http://apache.org/dav/props/">T</A:executable></D:prop></D:set></D:propertyupdate>`)

	checked := 0
	filepath.WalkDir(dir, func(p string, d fs.DirEntry, err error) error {
		info, _ := d.Info()
		switch {
		case d.IsDir() && info.Mode().Perm() != 0700:
			t.Errorf("folder %s has mode %v", p, info.Mode())
		case !d.IsDir() && info.Mode() != 0600:
			t.Errorf("file %s has mode %v", p, info.Mode())
		}
		checked++
		return nil
	})
	if checked < 9 {
		t.Errorf("only %d entries were checked", checked)
	}
}

func TestChunkedUpload(t *testing.T) {
	_, f, _ := newStore(t)
	put(t, f, "a.bin", "old contents")

	send := func(offset int64, chunk string) (int64, error) {
		return f.WriteChunk("a.bin", "upload-0001", offset, 10, strings.NewReader(chunk))
	}
	if n, err := send(0, "01234"); n != 5 || err != nil {
		t.Fatalf("first chunk = %d, %v", n, err)
	}
	if _, err := send(7, "789"); !errors.Is(err, fs.ErrExist) {
		t.Errorf("a gap = %v, want a conflict", err)
	}
	// a chunk whose answer was lost is sent again
	if n, err := send(3, "34"); n != 5 || err != nil {
		t.Errorf("repeated chunk = %d, %v", n, err)
	}
	if got := read(t, f, "a.bin"); got != "old contents" {
		t.Errorf("an unfinished upload is already visible: %q", got)
	}
	if n, err := send(5, "56789"); n != 10 || err != nil {
		t.Fatalf("last chunk = %d, %v", n, err)
	}
	if got := read(t, f, "a.bin"); got != "0123456789" {
		t.Errorf("a.bin = %q", got)
	}
	checkUsage(t, f, 10)

	if _, err := f.WriteChunk("b", "upload-0002", 0, 3, strings.NewReader("too long")); !errors.Is(err, fs.ErrInvalid) {
		t.Errorf("a body longer than total = %v, want invalid", err)
	}
	checkUsage(t, f, 10)

	put(t, f, "empty", "")
	if got := read(t, f, "empty"); got != "" {
		t.Errorf("empty = %q", got)
	}
}

func read(t *testing.T, f *Folder, name string) string {
	t.Helper()
	file, _, err := f.Open(name)
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	data, _ := io.ReadAll(file)
	return string(data)
}

func TestSizeLimitCoversBothSides(t *testing.T) {
	store, f, _ := newStore(t)
	f.settings.MaxBytes = 100
	base := guest(t, store).URL + "/" + f.settings.Token

	put(t, f, "a", strings.Repeat("a", 60))
	if _, err := f.WriteChunk("b", "upload-test", 0, 41, strings.NewReader(strings.Repeat("b", 41))); !errors.Is(err, ErrFull) {
		t.Errorf("console write over the limit = %v, want ErrFull", err)
	}
	if status, _ := do(t, "PUT", base+"/b", strings.Repeat("b", 41)); status != http.StatusInsufficientStorage {
		t.Errorf("VM write over the limit = %d, want 507", status)
	}
	// without a Content-Length the limit is only hit while writing
	req, _ := http.NewRequest("PUT", base+"/c", io.MultiReader(strings.NewReader(strings.Repeat("c", 5000))))
	res, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	res.Body.Close()
	if res.StatusCode < 400 {
		t.Errorf("chunked VM write over the limit = %d", res.StatusCode)
	}
	if used, _ := f.Usage(); used > 100 {
		t.Errorf("used = %d, over the limit", used)
	}
	f.Remove("c")

	if status, _ := do(t, "PUT", base+"/a", strings.Repeat("A", 100)); status >= 400 {
		t.Errorf("replacing a file with one that fits = %d", status)
	}
	checkUsage(t, f, 100)
	do(t, "PUT", base+"/a", "small")
	checkUsage(t, f, 5)
	do(t, "COPY", base+"/a", "", "Destination", base+"/d")
	checkUsage(t, f, 10)
	do(t, "MOVE", base+"/a", "", "Destination", base+"/d", "Overwrite", "T")
	checkUsage(t, f, 5)
	do(t, "DELETE", base+"/d", "")
	checkUsage(t, f, 0)
}

func TestVMAndConsoleSeeTheSameFiles(t *testing.T) {
	store, f, _ := newStore(t)
	base := guest(t, store).URL + "/" + f.settings.Token

	put(t, f, "from console/hello.txt", "hi")
	if status, body := do(t, "GET", base+"/from%20console/hello.txt", ""); status != 200 || body != "hi" {
		t.Errorf("VM read = %d %q", status, body)
	}
	if status, body := do(t, "PROPFIND", base+"/", "", "Depth", "1"); status != 207 || !strings.Contains(body, "from%20console") {
		t.Errorf("VM listing = %d %s", status, body)
	}
	if status, _ := do(t, "PUT", base+"/from%20console/vm.txt", "from the vm"); status != 201 {
		t.Errorf("VM write = %d", status)
	}
	if got := read(t, f, "from console/vm.txt"); got != "from the vm" {
		t.Errorf("console read = %q", got)
	}

	if err := f.Move("from console/vm.txt", "from console/hello.txt"); !errors.Is(err, fs.ErrExist) {
		t.Errorf("moving onto a file = %v, want a conflict", err)
	}
	if err := f.Move("from console", "from console/x"); !errors.Is(err, fs.ErrInvalid) {
		t.Errorf("moving a folder into itself = %v, want invalid", err)
	}
	if err := f.Mkdir("a dir"); err != nil {
		t.Fatal(err)
	}
	if err := f.Move("from console/vm.txt", "a dir/renamed.txt"); err != nil {
		t.Error(err)
	}
	entries, err := f.List("")
	if err != nil || len(entries) != 2 || entries[0].Name() != "a dir" {
		t.Errorf("List = %v, %v", entries, err)
	}
}

func TestFoldersAreSeparateAndNeedTheirToken(t *testing.T) {
	store, one, dir := newStore(t)
	two, err := store.Set("vm2", 1)
	if err != nil {
		t.Fatal(err)
	}
	put(t, one, "private.txt", "vm1 only")
	srv := guest(t, store)

	for _, p := range []string{
		"/", "/vm1/private.txt", "/private.txt", "/setup/nope.sh", "/setup/" + one.settings.Token + ".exe",
		"/" + two.settings.Token + "/private.txt", "/" + two.settings.Token + "/../" + "vm1/files/private.txt",
		"/" + two.settings.Token + "/%2e%2e/%2e%2e/vm1/files/private.txt", "/" + one.settings.Token + "/../folder.json",
	} {
		if status, body := do(t, "GET", srv.URL+p, ""); status < 400 || strings.Contains(body, "vm1 only") || strings.Contains(body, "token") {
			t.Errorf("GET %s = %d %q", p, status, body)
		}
	}
	if status, _ := do(t, "PUT", srv.URL+"/x", "x"); status != 404 {
		t.Errorf("PUT outside any folder = %d", status)
	}
	if status, _ := do(t, "OPTIONS", srv.URL+"/", ""); status != 200 { // Windows asks this first
		t.Errorf("OPTIONS / = %d", status)
	}

	// everything is still there after a restart, with the same address
	again, err := OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	reopened, err := again.Get("vm1")
	if err != nil || reopened.settings.Token != one.settings.Token || read(t, reopened, "private.txt") != "vm1 only" {
		t.Fatalf("after a restart: %+v, %v", reopened, err)
	}
	checkUsage(t, reopened, 8)

	if err := store.Delete("vm1"); err != nil {
		t.Fatal(err)
	}
	if status, _ := do(t, "GET", srv.URL+"/"+one.settings.Token+"/private.txt", ""); status != 404 {
		t.Errorf("a deleted folder still answers: %d", status)
	}
	if _, err := os.Stat(filepath.Join(dir, "vm1")); !os.IsNotExist(err) {
		t.Errorf("files are left after deleting the folder: %v", err)
	}
	if _, err := store.Get("vm2"); err != nil {
		t.Error("deleting one folder removed another")
	}
}

func TestAbandonedUploadsAreRemoved(t *testing.T) {
	_, f, dir := newStore(t)
	f.WriteChunk("big", "upload-old1", 0, 100, strings.NewReader("only a part"))
	checkUsage(t, f, 11)
	old := time.Now().Add(-2 * abandonedAfter)
	os.Chtimes(filepath.Join(dir, "vm1", uploadsDir, "upload-old1"), old, old)
	put(t, f, "new", "abc")
	checkUsage(t, f, 3)
}

func TestSetupScripts(t *testing.T) {
	store, f, _ := newStore(t)
	srv := guest(t, store)
	want := "http://192.168.122.1:6338/" + f.settings.Token
	for _, kind := range []string{"sh", "ps1"} {
		status, body := do(t, "GET", srv.URL+"/setup/"+f.settings.Token+"."+kind, "")
		if status != 200 || !strings.Contains(body, want) || strings.Contains(body, "@URL@") {
			t.Errorf("%s script = %d\n%s", kind, status, body)
		}
	}
}

func TestRoutes(t *testing.T) {
	store, _, dir := newStore(t)
	e := echo.New()
	g := NewGuestServer(store, nil)
	g.setState("192.168.122.1:6338", nil)
	RegisterRoutes(e.Group(""), store, g, func(name string) error {
		if name == "gone" {
			return fmt.Errorf("domain not found")
		}
		return nil
	})
	srv := httptest.NewServer(e)
	defer srv.Close()
	call := func(method, path, body string) (int, string) {
		return do(t, method, srv.URL+path, body, "Content-Type", "application/json")
	}

	if status, body := call("GET", "/api/vms/shared-folder?name=other", ""); status != 200 || !strings.Contains(body, `"enabled":false`) {
		t.Errorf("VM without a folder = %d %s", status, body)
	}
	if status, _ := call("POST", "/api/vms/shared-folder", `{"name":"gone","max_gib":1}`); status != 404 {
		t.Errorf("folder for a VM that doesn't exist = %d", status)
	}
	if status, _ := call("POST", "/api/vms/shared-folder", `{"name":"vm1","max_gib":0}`); status != 400 {
		t.Errorf("no size limit = %d", status)
	}
	status, body := call("POST", "/api/vms/shared-folder", `{"name":"vm1","max_gib":3}`)
	var folder server.SharedFolder
	json.Unmarshal([]byte(body), &folder)
	if status != 200 || folder.MaxBytes != 3<<30 || !strings.HasPrefix(folder.Mount.URL, "http://192.168.122.1:6338/") {
		t.Errorf("resize = %d %s", status, body)
	}

	content := server.SharedFolderContentPath + "?name=vm1&path=" + url.QueryEscape("d/ü #1.txt")
	if status, body := call("PUT", content+"&upload_id=upload-test&offset=0&total=5", "hello"); status != 200 || !strings.Contains(body, `"complete":true`) {
		t.Fatalf("upload = %d %s", status, body)
	}
	if status, body := do(t, "GET", srv.URL+content, "", "Range", "bytes=1-3"); status != 206 || body != "ell" {
		t.Errorf("range = %d %q", status, body)
	}
	if status, body := call("GET", "/api/vms/shared-folder/files?name=vm1&path=d", ""); status != 200 || !strings.Contains(body, `"name":"ü #1.txt","type":"file","size":5`) {
		t.Errorf("list = %d %s", status, body)
	}
	for _, c := range []struct {
		path, body string
		want       int
	}{
		{"mkdir", `{"name":"vm1","path":"d"}`, 409},
		{"mkdir", `{"name":"vm1","path":"../d"}`, 400},
		{"move", `{"name":"vm1","path":"nope","new_path":"x"}`, 404},
		{"move", `{"name":"vm1","path":"d","new_path":"e"}`, 200},
		{"delete", `{"name":"vm1","path":"e"}`, 200},
		{"delete", `{"name":"vm1","path":"e"}`, 404},
		{"delete", `{"name":"other","path":"e"}`, 404},
	} {
		status, body := call("POST", "/api/vms/shared-folder/files/"+c.path, c.body)
		if status != c.want || strings.Contains(body, dir) {
			t.Errorf("%s %s = %d %s, want %d", c.path, c.body, status, body, c.want)
		}
	}
	if status, _ := call("POST", "/api/vms/shared-folder/delete", `{"name":"vm1"}`); status != 200 {
		t.Errorf("delete folder = %d", status)
	}
}

func TestConcurrentUseKeepsUsageRight(t *testing.T) {
	store, f, _ := newStore(t)
	base := guest(t, store).URL + "/" + f.settings.Token
	done := make(chan struct{})
	for i := range 8 {
		go func() {
			defer func() { done <- struct{}{} }()
			for j := range 20 {
				name := fmt.Sprintf("f%d", (i+j)%5)
				if i%2 == 0 {
					req, _ := http.NewRequest("PUT", base+"/"+name, bytes.NewReader(make([]byte, 1000+j)))
					if res, err := http.DefaultClient.Do(req); err == nil {
						res.Body.Close()
					}
				} else {
					f.WriteChunk(name, fmt.Sprintf("upload-%d-%d", i, j), 0, 10, strings.NewReader("0123456789"))
					f.Remove(name)
				}
			}
		}()
	}
	for range 8 {
		<-done
	}
	for i := range 5 {
		f.Remove(fmt.Sprintf("f%d", i))
	}
	checkUsage(t, f, 0)
}
