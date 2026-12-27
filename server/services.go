package server

// systemd services. Only files in /etc/systemd/system are ever written: saving a service
// that a package installed makes a copy there, which systemd uses instead of the original.

const (
	ServiceCustom    = "custom"    // its file is in /etc/systemd/system
	ServiceModified  = "modified"  // the same, but it replaces one that a package installed
	ServicePackaged  = "packaged"  // a package installed it
	ServiceGenerated = "generated" // something else made it, so its file can't be changed

	ServiceStart   = "start"
	ServiceStop    = "stop"
	ServiceRestart = "restart"
	ServiceEnable  = "enable" // start at boot
	ServiceDisable = "disable"
)

type Service struct {
	Name        string `json:"name"` // ends in .service
	Description string `json:"description"`
	Origin      string `json:"origin"`
	Load        string `json:"load"`    // e.g. "loaded", "masked" or "bad-setting"
	Active      string `json:"active"`  // e.g. "active", "inactive", "failed" or "activating"
	Sub         string `json:"sub"`     // more precisely, e.g. "running" or "exited"
	Enabled     string `json:"enabled"` // e.g. "enabled", "disabled" or "static" (can't be enabled)
	Daemon      bool   `json:"daemon"`  // whether it's this daemon, which can't be stopped from the console
}

type ServiceDetails struct {
	Service
	Path     string   `json:"path"`     // of its file, empty if it has none
	Editable bool     `json:"editable"` // whether it can be saved
	Content  string   `json:"content"`
	Revision string   `json:"revision"` // of the content, for saving it
	DropIns  []string `json:"drop_ins"` // files that change its settings
	// what systemd found wrong in a file that was just saved
	Warnings []string `json:"warnings"`

	Since    int64  `json:"since"`     // when it got into its active state, in unix seconds; 0 if never
	PID      int    `json:"pid"`       // 0 if it isn't running
	Memory   uint64 `json:"memory"`    // bytes, 0 if unknown
	Restarts int    `json:"restarts"`  // by systemd, since it was last started by hand
	Result   string `json:"result"`    // why it stopped, e.g. "success" or "exit-code"
	ExitCode int    `json:"exit_code"` // of its main process
}

type ServiceTargetReq struct {
	Name string `json:"name"`
}

type SaveServiceReq struct {
	Name     string `json:"name"`
	Content  string `json:"content"`
	Revision string `json:"revision"` // of the content that was changed, empty for a new service
}

type ServiceActionReq struct {
	Name   string `json:"name"`
	Action string `json:"action"`
}

type ServiceLogs struct {
	Lines []string `json:"lines"` // oldest first
}

var ListServicesRequest = StaticRequestInfo[struct{}, []Service]{
	Method: "GET",
	Path:   "/api/services/list",
}
var GetServiceRequest = StaticRequestInfo[struct{}, ServiceDetails]{
	Method: "GET",
	Path:   "/api/services/get",
}
var SaveServiceRequest = StaticRequestInfo[SaveServiceReq, ServiceDetails]{
	Method: "POST",
	Path:   "/api/services/save",
}
var DeleteServiceRequest = StaticRequestInfo[ServiceTargetReq, struct{}]{
	Method: "POST",
	Path:   "/api/services/delete",
}
var ServiceActionRequest = StaticRequestInfo[ServiceActionReq, ServiceDetails]{
	Method: "POST",
	Path:   "/api/services/action",
}
var GetServiceLogsRequest = StaticRequestInfo[struct{}, ServiceLogs]{
	Method: "GET",
	Path:   "/api/services/logs",
}
