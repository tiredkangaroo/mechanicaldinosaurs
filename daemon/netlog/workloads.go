package netlog

import (
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

// workloads finds what a control group (cgroup) runs. systemd puts every service in its
// own, and Kubernetes every container.
type workloads struct {
	root    string // where cgroup v2 is mounted
	podLogs string // the kubelet's log folder, which has a folder for each pod

	known map[uint64]server.NetworkWorkload
}

func newWorkloads(root, podLogs string) *workloads {
	return &workloads{root: root, podLogs: podLogs, known: map[uint64]server.NetworkWorkload{}}
}

func (w *workloads) lookup(id uint64) server.NetworkWorkload { return w.known[id] }

const maxKnownCgroups = 20000

// refresh reads the control groups there are now if one of ids is new. Those that are gone
// are remembered, as their traffic may still have to be recorded. IDs aren't used again.
func (w *workloads) refresh(ids ...uint64) {
	missing := false
	for _, id := range ids {
		// a pod that is just starting may not have its log folder yet
		if known, ok := w.known[id]; !ok || (known.Kind == server.WorkloadPod && known.Name == "") {
			missing = true
		}
	}
	if !missing {
		return
	}
	if len(w.known) > maxKnownCgroups {
		clear(w.known)
	}
	pods := w.pods()
	_ = filepath.WalkDir(w.root, func(path string, entry fs.DirEntry, err error) error {
		if err != nil || !entry.IsDir() {
			return nil // it can disappear while we're reading
		}
		if id, ok := cgroupID(path); ok {
			relative, _ := filepath.Rel(w.root, path)
			w.known[id] = describeCgroup(relative, pods)
		}
		return nil
	})
	for _, id := range ids {
		w.known[id] = w.known[id] // empty if it was already gone: don't look for it again
	}
}

// pods returns the pods on this machine by UID. The kubelet names each one's log folder
// <namespace>_<name>_<uid>, so this doesn't need access to the Kubernetes API.
func (w *workloads) pods() map[string]server.NetworkWorkload {
	pods := map[string]server.NetworkWorkload{}
	entries, _ := os.ReadDir(w.podLogs) // there is none without Kubernetes
	for _, entry := range entries {
		parts := strings.Split(entry.Name(), "_")
		if len(parts) == 3 {
			pods[parts[2]] = server.NetworkWorkload{Kind: server.WorkloadPod, Namespace: parts[0], Name: parts[1], PodUID: parts[2]}
		}
	}
	return pods
}

var podUID = regexp.MustCompile(`pod([0-9a-f]{8}([-_][0-9a-f]{4}){3}[-_][0-9a-f]{12}|[0-9a-f]{32})`)

// describeCgroup tells what a control group is for from its path below the root.
func describeCgroup(path string, pods map[string]server.NetworkWorkload) server.NetworkWorkload {
	if strings.Contains(path, "kubepods") {
		if match := podUID.FindStringSubmatch(path); match != nil {
			uid := strings.ReplaceAll(match[1], "_", "-") // systemd doesn't allow dashes there
			if pod, ok := pods[uid]; ok {
				return pod
			}
			return server.NetworkWorkload{Kind: server.WorkloadPod, PodUID: uid}
		}
	}
	parts := strings.Split(path, "/")
	for i := len(parts) - 1; i >= 0; i-- {
		if strings.HasSuffix(parts[i], ".service") {
			return server.NetworkWorkload{Kind: server.WorkloadService, Name: parts[i]}
		}
	}
	if path == "." {
		return server.NetworkWorkload{Detail: "kernel"} // e.g. WireGuard; processes are never in the root group
	}
	return server.NetworkWorkload{Detail: parts[len(parts)-1]} // e.g. session-12.scope
}
