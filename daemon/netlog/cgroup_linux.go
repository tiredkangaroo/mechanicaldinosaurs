package netlog

import "golang.org/x/sys/unix"

// cgroupID returns the ID that the kernel has for a control group: its folder's inode.
func cgroupID(path string) (uint64, bool) {
	var stat unix.Stat_t
	if err := unix.Lstat(path, &stat); err != nil {
		return 0, false
	}
	return stat.Ino, true
}
