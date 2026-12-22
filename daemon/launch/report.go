package launch

import (
	"io"
	"net/http"
	"strconv"
	"strings"
	"unicode"
)

const maxReportSize = 64 << 10

// guestReport is what a VM says about itself. VMs run whatever their users gave them,
// so nothing in it is trusted: it only ever changes the text shown for that VM.
type guestReport struct {
	state   string
	message string
	files   map[int]fileReport
}

type fileReport struct {
	ok     bool
	detail string // the file's name, or what went wrong
}

// parseReport reads lines of "state <state>", "message <text>", and
// "file <index> ok|failed <name or problem>".
func parseReport(text string) (guestReport, bool) {
	report := guestReport{files: map[int]fileReport{}}
	for line := range strings.Lines(text) {
		kind, rest, _ := strings.Cut(strings.TrimSpace(line), " ")
		switch kind {
		case "state":
			report.state = rest
		case "message":
			report.message = clean(rest, 500)
		case "file":
			number, rest, _ := strings.Cut(rest, " ")
			result, detail, _ := strings.Cut(rest, " ")
			index, err := strconv.Atoi(number)
			if err != nil || index < 0 || index >= maxFiles {
				continue
			}
			report.files[index] = fileReport{ok: result == "ok", detail: clean(detail, 255)}
		}
	}
	switch report.state {
	case stateDownloading, stateReady, stateFailed:
		return report, true
	}
	return report, false
}

func clean(s string, limit int) string {
	s = strings.Map(func(r rune) rune {
		if !unicode.IsPrint(r) {
			return -1
		}
		return r
	}, strings.ToValidUTF8(s, ""))
	if runes := []rune(s); len(runes) > limit {
		s = string(runes[:limit]) + "…"
	}
	return s
}

// ServeHTTP takes reports from VMs, on their own network: POST /launch/<token>. It also
// gives them the files that were uploaded for them.
func (m *Manager) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	token := strings.TrimPrefix(r.URL.Path, "/launch/")
	if token, number, ok := strings.Cut(token, "/files/"); ok && r.Method == http.MethodGet {
		m.serveUpload(w, r, token, number)
		return
	}
	if r.Method != http.MethodPost || token == "" {
		http.NotFound(w, r)
		return
	}
	body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxReportSize))
	if err != nil {
		http.Error(w, "too long", http.StatusRequestEntityTooLarge)
		return
	}
	report, ok := parseReport(string(body))
	if !ok {
		http.Error(w, "unknown state", http.StatusBadRequest)
		return
	}
	if !m.receive(token, report) {
		http.NotFound(w, r)
		return
	}
	w.WriteHeader(http.StatusNoContent)
}

// byToken finds the launch a VM's token belongs to. m.mu is held.
func (m *Manager) byToken(token string) *record {
	for _, l := range m.launches {
		if l.Token == token {
			return l
		}
	}
	return nil
}

func (m *Manager) receive(token string, report guestReport) bool {
	m.mu.Lock()
	b := m.buildTokens[token]
	l := m.byToken(token)
	m.mu.Unlock()

	if b != nil {
		select {
		case b.report <- report:
			return true
		default: // it sends the same thing again
			return false
		}
	}
	if l == nil {
		return false
	}
	m.update(l, func() {
		if l.State != stateStarting && l.State != stateDownloading {
			return
		}
		l.State, l.Error = report.state, ""
		if report.state == stateFailed {
			l.Error = dv(report.message, "the VM couldn't be set up")
		}
		for i := range l.Files {
			file, ok := report.files[i]
			switch {
			case ok && file.ok:
				l.Files[i].State, l.Files[i].Name, l.Files[i].Error = "done", file.detail, ""
			case ok:
				l.Files[i].State, l.Files[i].Error = "failed", dv(file.detail, "the download failed")
				if l.Files[i].URL != "" {
					l.Files[i].Name = ""
				}
			}
		}
		if l.State != stateDownloading {
			m.removeUploads(l) // the VM has them
		}
	})
	return true
}
