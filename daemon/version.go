package main

import "runtime/debug"

// version is the short hash of the commit the daemon was built from. `go build` records the
// commit by itself when it runs in a git checkout. It's empty when there is none, such as
// with `go run`.
var version = buildCommit()

func buildCommit() string {
	build, ok := debug.ReadBuildInfo()
	if !ok {
		return ""
	}
	for _, setting := range build.Settings {
		if setting.Key == "vcs.revision" {
			return setting.Value[:min(7, len(setting.Value))]
		}
	}
	return ""
}
