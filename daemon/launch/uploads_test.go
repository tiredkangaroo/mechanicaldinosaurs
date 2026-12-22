package launch

import (
	"errors"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

func status(err error) int {
	if e := (server.ErrorResponse{}); errors.As(err, &e) {
		return e.Status
	}
	return 0
}

func (f *fixture) get(path string) (int, string) {
	w := httptest.NewRecorder()
	f.ServeHTTP(w, httptest.NewRequest("GET", path, nil))
	return w.Code, w.Body.String()
}

func TestUploads(t *testing.T) {
	f := newFixture(t, sum("cloud image"))
	l, err := f.Launch(server.LaunchVMReq{
		System: "debian-13", Name: "box", URLs: []string{"https://example.com/a"},
		Files: []server.VMLaunchUpload{{Name: "../my app.sh", Size: 10}, {Name: ".empty"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	if l.Files[1].Name != ".._my app.sh" || l.Files[1].State != fileUploading || l.Files[2].Name != ".empty" {
		t.Errorf("files = %+v", l.Files)
	}
	token := f.launches["box"].Token
	path := "/launch/" + token + "/files/1"

	for name, test := range map[string]struct {
		vm     string
		index  int
		offset int64
		body   string
		want   int
	}{
		"no launch": {"nope", 1, 0, "", 404},
		"a url":     {"box", 0, 0, "", 404},
		"no file":   {"box", 3, 0, "", 404},
		"negative":  {"box", 1, -1, "", 400},
		"gap":       {"box", 1, 5, "", 409},
		"too long":  {"box", 1, 0, "12345678901", 400},
	} {
		if _, err := f.WriteUpload(test.vm, test.index, test.offset, strings.NewReader(test.body)); status(err) != test.want {
			t.Errorf("%s: %v", name, err)
		}
	}
	if got, err := f.WriteUpload("box", 1, 0, strings.NewReader("hello!!!")); err != nil || got.Received != 8 || got.Complete {
		t.Fatalf("first part: %+v, %v", got, err)
	}
	if code, _ := f.get(path); code != 404 {
		t.Error("served half a file")
	}
	eventually(t, "the image", func() bool { l, _ := f.Get("box"); return l.Step == "Waiting for the files to be uploaded" })
	time.Sleep(30 * time.Millisecond)
	if f.hypervisor.vm("box") != nil {
		t.Fatal("started without its files")
	}

	// a restart keeps what has arrived; the last part is sent twice
	f.reopen(t)
	for range 2 {
		if got, err := f.WriteUpload("box", 1, 5, strings.NewReader("world")); err != nil || !got.Complete {
			t.Fatalf("last part: %+v, %v", got, err)
		}
	}
	if info, _ := os.Stat(f.uploadPath("box", 1)); info.Mode().Perm() != 0600 {
		t.Errorf("mode = %v", info.Mode())
	}
	if got, err := f.WriteUpload("box", 2, 0, strings.NewReader("")); err != nil || !got.Complete {
		t.Fatalf("empty file: %+v, %v", got, err)
	}
	f.waitState(t, "box", stateStarting)

	if code, body := f.get(path); code != 200 || body != "helloworld" {
		t.Errorf("the VM got %d %q", code, body)
	}
	for _, wrong := range []string{"/launch/wrong/files/1", "/launch/" + token + "/files/0", "/launch/" + token + "/files/9",
		"/launch/" + token + "/files/-1", "/launch/" + token + "/files/../launch.json", "/launch//files/1"} {
		if code, _ := f.get(wrong); code != 404 {
			t.Errorf("GET %s = %d", wrong, code)
		}
	}
	f.post("/launch/"+token, "state ready\nfile 0 ok a\nfile 1 failed no space\nfile 2 ok .empty")
	if l, _ := f.Get("box"); l.Files[1].Name != ".._my app.sh" || l.Files[1].Error != "no space" {
		t.Errorf("files = %+v", l.Files)
	}
	if _, err := os.Stat(f.uploadsDir("box")); !os.IsNotExist(err) {
		t.Error("kept the files after the VM fetched them")
	}
}

func TestUnfinishedUploads(t *testing.T) {
	f := newFixture(t, sum("cloud image"))
	req := server.LaunchVMReq{System: "debian-13", Name: "box", Files: []server.VMLaunchUpload{{Name: "a", Size: 5}}}
	f.Launch(req)
	f.WriteUpload("box", 0, 0, strings.NewReader("abc"))
	f.mu.Lock()
	f.launches["box"].lastUpload = time.Now().Add(-uploadTimeout - time.Minute)
	f.mu.Unlock()
	if l := f.waitState(t, "box", stateFailed); !strings.Contains(l.Error, "never completely uploaded") {
		t.Errorf("error = %q", l.Error)
	}
	if _, err := os.Stat(f.uploadsDir("box")); !os.IsNotExist(err) {
		t.Error("kept files nobody will fetch")
	}
	if _, err := f.WriteUpload("box", 0, 3, strings.NewReader("de")); status(err) != 409 {
		t.Errorf("wrote to a failed launch: %v", err)
	}

	f.Launch(req) // again, and cancelled while a part is on its way
	f.WriteUpload("box", 0, 0, strings.NewReader("abc"))
	if err := f.Cancel("box"); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(f.launchDir("box")); !os.IsNotExist(err) {
		t.Error("kept a cancelled launch's files")
	}
}
