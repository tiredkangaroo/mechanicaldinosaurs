package server

type Process struct {
	PID        int32   `json:"pid"`
	Name       string  `json:"name"`
	Command    string  `json:"command"` // with its arguments, which can have secrets in them; empty for kernel threads
	User       string  `json:"user"`
	CPUPercent float64 `json:"cpu_percent"` // of the whole machine, so 100 is every core
	Memory     uint64  `json:"memory"`      // resident, in bytes
	// Bytes per second read from and written to storage. Null if it can't be measured.
	DiskRead  *float64 `json:"disk_read"`
	DiskWrite *float64 `json:"disk_write"`
}

type ProcessList struct {
	Processes      []Process `json:"processes"`
	MemoryCapacity uint64    `json:"memory_capacity"`
}

var ListProcessesRequest = StaticRequestInfo[struct{}, ProcessList]{
	Method: "GET",
	Path:   "/api/processes/list",
}
