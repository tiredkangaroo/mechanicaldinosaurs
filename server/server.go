package server

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"

	"github.com/labstack/echo/v4"
)

type Info struct {
	Version string `json:"version"` // short hash of the commit the daemon was built from, empty if unknown

	// host info
	OS        string `json:"os"`
	OSRelease string `json:"os_release"`
	Hostname  string `json:"hostname"`
	Uptime    uint64 `json:"uptime"` // system uptime in seconds

	// cpu info
	CPU      string  `json:"cpu"`       // cpu model
	CPUArch  string  `json:"arch"`      // architecture
	CPUNum   int     `json:"cpu_num"`   // number of cpu cores
	CPUUsage float64 `json:"cpu_usage"` // cpu usage percentage
	CPUTemp  float64 `json:"cpu_temp"`  // cpu temperature in Celsius

	// memory info
	MemoryCapacity uint64 `json:"memory"`      // total memory in bytes
	MemoryUsed     uint64 `json:"memory_used"` // used memory in bytes

	// storage info
	StorageCapacity uint64 `json:"storage_capacity"` // total storage capacity in bytes
	StorageUsed     uint64 `json:"storage_used"`     // used storage in bytes

	// battery info
	HasBattery bool   `json:"has_battery"`       // whether the system has a battery
	Battery    string `json:"battery,omitempty"` // battery model
}

func (i Info) Map() map[string]any {
	return map[string]any{
		"version":          i.Version,
		"os":               i.OS,
		"os_release":       i.OSRelease,
		"hostname":         i.Hostname,
		"uptime":           i.Uptime,
		"cpu":              i.CPU,
		"arch":             i.CPUArch,
		"cpu_num":          i.CPUNum,
		"cpu_usage":        i.CPUUsage,
		"cpu_temp":         i.CPUTemp,
		"memory":           i.MemoryCapacity,
		"memory_used":      i.MemoryUsed,
		"storage_capacity": i.StorageCapacity,
		"storage_used":     i.StorageUsed,
		"has_battery":      i.HasBattery,
		"battery":          i.Battery,
	}
}

type Service struct {
	Name        string `json:"name"` // will be in form: name.service
	Description string `json:"description"`
	Status      string `json:"status"`
	Contents    string `json:"contents"` // full content of the service file
}

type VMConfig struct {
	Name          string `json:"name"`
	VCPUs         uint   `json:"vcpus"`
	MemoryMiB     uint   `json:"memory_mib"`
	BootFile      string `json:"boot_file"`      // $MECHANICAL_DINOSAURS_DATA/boot_files/<boot_file> should exist on the server
	DiskGiB       uint   `json:"disk_gib"`       // size of the primary qcow2 disk
	NetworkBridge string `json:"network_bridge"` // e.g. "virbr0" (default NAT bridge)
	GraphicsType  string `json:"graphics_type"`  // e.g. "spice" or "vnc"
}

type VM struct {
	Config        VMConfig `json:"config"`
	Status        string   `json:"status"`
	MemoryUsedMiB uint     `json:"memory_used_mib"` // actual used memory in MiB
	DiskUsedGiB   uint     `json:"disk_used_gib"`   // actual used disk space in GiB

	// whether the VM is running with a display the console can show in the browser
	BrowserDisplay bool `json:"browser_display"`

	// whether it was launched from an image, so there is a VMLaunch about it
	Launched bool `json:"launched"`
}

func Call[Req any, Res any](reqinfo StaticRequestInfo[Req, Res], hostport string, req Req, authorization string) (*Res, error) {
	data, err := json.Marshal(req)
	if err != nil {
		return nil, err
	}
	// NOTE: certs when??
	httpReq, err := http.NewRequest(reqinfo.Method, "http://"+hostport+reqinfo.Path, bytes.NewReader(data))
	if err != nil {
		return nil, err
	}
	httpReq.Header.Set("Content-Type", "application/json")
	httpReq.Header.Set("Authorization", "Bearer "+authorization)

	resp, err := http.DefaultClient.Do(httpReq)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		var errResp map[string]string
		if err := json.NewDecoder(resp.Body).Decode(&errResp); err != nil {
			return nil, fmt.Errorf("request failed with status %d and invalid error response", resp.StatusCode)
		}
		if errMessage, ok := errResp["error"]; ok {
			return nil, errors.New(errMessage)
		} else {
			return nil, fmt.Errorf("request failed with status %d and no error message", resp.StatusCode)
		}
	}

	var res Res
	if any(res) != any(struct{}{}) { // only try to decode if response is not empty struct
		if err := json.NewDecoder(resp.Body).Decode(&res); err != nil {
			return nil, err
		}
	}
	return &res, nil
}

func Handle[Req any, Res any](group *echo.Group, reqinfo StaticRequestInfo[Req, Res], handler func(echo.Context, Req) (*Res, error)) {
	group.Add(reqinfo.Method, reqinfo.Path, func(c echo.Context) error {
		var req Req
		if err := c.Bind(&req); err != nil {
			return c.JSON(400, map[string]string{"error": "invalid request body"})
		}
		res, err := handler(c, req)
		if err == nil {
			return c.JSON(200, res)
		}
		if errResp, ok := err.(ErrorResponse); ok {
			return c.JSON(errResp.Status, map[string]string{"error": errResp.Message})
		}
		return c.JSON(500, map[string]string{"error": err.Error()})
	})
}

// static request stuff (method & path) but also the request and response types for type safety in handlers and calls
type StaticRequestInfo[Req any, Res any] struct {
	Method string
	Path   string
}

// erroneous response.
type ErrorResponse struct {
	Status  int    `json:"status"`
	Message string `json:"error"`
}

func (e ErrorResponse) Error() string {
	return e.Message
}

var GetInfoRequest = StaticRequestInfo[struct{}, Info]{
	Method: "GET",
	Path:   "/api/info",
}

// vm

var GetVMAvailableRequest = StaticRequestInfo[struct{}, struct{}]{
	Method: "GET",
	Path:   "/api/vms/available",
}

var ListVMsRequest = StaticRequestInfo[struct{}, []VM]{
	Method: "GET",
	Path:   "/api/vms/list",
}

var AvailableBootFilesRequest = StaticRequestInfo[struct{}, []string]{
	Method: "GET",
	Path:   "/api/vms/boot-files",
}

var CreateVMRequest = StaticRequestInfo[VMConfig, struct{}]{
	Method: "POST",
	Path:   "/api/vms/create",
}

type VMTargetReq struct {
	Name string `json:"name"`
}

var GetVMRequest = StaticRequestInfo[struct{}, VM]{
	Method: "GET",
	Path:   "/api/vms/get",
}
var StartVMRequest = StaticRequestInfo[VMTargetReq, struct{}]{
	Method: "POST",
	Path:   "/api/vms/start",
}
var StopVMRequest = StaticRequestInfo[VMTargetReq, struct{}]{
	Method: "POST",
	Path:   "/api/vms/stop",
}
var RestartVMRequest = StaticRequestInfo[VMTargetReq, struct{}]{
	Method: "POST",
	Path:   "/api/vms/restart",
}
var DeleteVMRequest = StaticRequestInfo[VMTargetReq, struct{}]{
	Method: "POST",
	Path:   "/api/vms/delete",
}

var DownloadISORequest = StaticRequestInfo[DownloadISOReq, struct{}]{
	Method: "POST",
	Path:   "/api/vms/download-iso",
}

type DownloadISOReq struct {
	URL     string `json:"url"`
	OSName  string `json:"os_name"` // e.g. "ubuntu-desktop" or "ubuntu-server"
	Version string `json:"version"` // e.g. "22.04" or "26.04"
}

// shared folders: one per VM, kept by the daemon and used by the VM as a network drive.
// files are read and written with GET and PUT on SharedFolderContentPath.

type SharedFolder struct {
	Enabled   bool              `json:"enabled"` // the fields below are only set if it is
	MaxBytes  int64             `json:"max_bytes"`
	UsedBytes int64             `json:"used_bytes"`
	CreatedAt string            `json:"created_at,omitempty"` // RFC 3339
	Mount     SharedFolderMount `json:"mount"`
}

// SharedFolderMount is how to connect to the folder from inside the VM. The URL
// holds the folder's secret token.
type SharedFolderMount struct {
	URL            string `json:"url,omitempty"`
	LinuxCommand   string `json:"linux_command,omitempty"`
	WindowsCommand string `json:"windows_command,omitempty"`
	Error          string `json:"error,omitempty"` // why VMs can't connect right now
}

type SharedFile struct {
	Name       string `json:"name"`
	Type       string `json:"type"` // "file" or "directory"
	Size       int64  `json:"size"`
	ModifiedAt string `json:"modified_at"` // RFC 3339
}

type SetSharedFolderReq struct {
	Name   string `json:"name"`
	MaxGiB int    `json:"max_gib"`
}

type SharedFileReq struct {
	Name    string `json:"name"` // of the VM
	Path    string `json:"path"`
	NewPath string `json:"new_path,omitempty"` // only for moving
}

type SharedFileUpload struct {
	Received int64 `json:"received"`
	Complete bool  `json:"complete"`
}

var GetSharedFolderRequest = StaticRequestInfo[struct{}, SharedFolder]{
	Method: "GET",
	Path:   "/api/vms/shared-folder",
}
var SetSharedFolderRequest = StaticRequestInfo[SetSharedFolderReq, SharedFolder]{
	Method: "POST",
	Path:   "/api/vms/shared-folder",
}
var DeleteSharedFolderRequest = StaticRequestInfo[VMTargetReq, struct{}]{
	Method: "POST",
	Path:   "/api/vms/shared-folder/delete",
}
var ListSharedFilesRequest = StaticRequestInfo[struct{}, []SharedFile]{
	Method: "GET",
	Path:   "/api/vms/shared-folder/files",
}
var MakeSharedDirectoryRequest = StaticRequestInfo[SharedFileReq, struct{}]{
	Method: "POST",
	Path:   "/api/vms/shared-folder/files/mkdir",
}
var MoveSharedFileRequest = StaticRequestInfo[SharedFileReq, struct{}]{
	Method: "POST",
	Path:   "/api/vms/shared-folder/files/move",
}
var DeleteSharedFileRequest = StaticRequestInfo[SharedFileReq, struct{}]{
	Method: "POST",
	Path:   "/api/vms/shared-folder/files/delete",
}

// launches: VMs that start with their system set up and some files downloaded.

type VMLaunchOptions struct {
	Arch     string           `json:"arch"` // "amd64" or "arm64"
	MaxVCPUs uint             `json:"max_vcpus"`
	Uploads  bool             `json:"uploads"` // whether files can be uploaded for a launch
	Systems  []VMLaunchSystem `json:"systems"`
}

type VMLaunchSystem struct {
	ID       string            `json:"id"` // e.g. "debian-13"
	Name     string            `json:"name"`
	Family   string            `json:"family"` // "linux" or "windows"
	Variants []VMLaunchVariant `json:"variants"`
}

// VMLaunchVariant is a system with or without a desktop, with the size it gets by default.
type VMLaunchVariant struct {
	Desktop      bool `json:"desktop"`
	Ready        bool `json:"ready"` // false if the next launch has to download or install it first
	VCPUs        uint `json:"vcpus"`
	MemoryMiB    uint `json:"memory_mib"`
	DiskGiB      uint `json:"disk_gib"`
	MinMemoryMiB uint `json:"min_memory_mib"`
	MinDiskGiB   uint `json:"min_disk_gib"`
}

// LaunchVMReq asks for a VM. Everything but the system can be left out.
type LaunchVMReq struct {
	System               string           `json:"system"`
	Desktop              bool             `json:"desktop"` // Windows always has one
	URLs                 []string         `json:"urls"`
	Files                []VMLaunchUpload `json:"files"` // to be sent with PUT on VMLaunchContentPath
	Name                 string           `json:"name"`
	VCPUs                uint             `json:"vcpus"`
	MemoryMiB            uint             `json:"memory_mib"`
	DiskGiB              uint             `json:"disk_gib"`
	AcceptWindowsLicense bool             `json:"accept_windows_license"`
}

type VMLaunchUpload struct {
	Name string `json:"name"`
	Size int64  `json:"size"`
}

// VMLaunchUploaded answers a part of a file.
type VMLaunchUploaded struct {
	Name     string `json:"name"`
	Received int64  `json:"received"`
	Complete bool   `json:"complete"`
}

// VMLaunchContentPath takes the files of a launch, in parts, with the query parameters
// name (the VM's), file (its position in the launch's files) and offset.
const VMLaunchContentPath = "/api/vms/launch/content"

type VMLaunch struct {
	Name       string `json:"name"`
	System     string `json:"system"`
	SystemName string `json:"system_name"`
	Desktop    bool   `json:"desktop"`
	// "preparing" (there is no VM yet), "starting", "downloading", "ready" or "failed"
	State        string         `json:"state"`
	Step         string         `json:"step,omitempty"`          // what is being prepared
	InstallingIn string         `json:"installing_in,omitempty"` // the VM the system is being installed in
	HasVM        bool           `json:"has_vm"`                  // whether its VM has been made
	Error        string         `json:"error,omitempty"`
	Files        []VMLaunchFile `json:"files"`
	CreatedAt    string         `json:"created_at"` // RFC 3339
}

type VMLaunchFile struct {
	URL   string `json:"url"`            // empty if the file is uploaded
	Size  int64  `json:"size,omitempty"` // of an uploaded file
	State string `json:"state"`          // "uploading", "waiting", "done" or "failed"
	Name  string `json:"name,omitempty"`
	Error string `json:"error,omitempty"`
}

var VMLaunchOptionsRequest = StaticRequestInfo[struct{}, VMLaunchOptions]{
	Method: "GET",
	Path:   "/api/vms/launch-options",
}
var LaunchVMRequest = StaticRequestInfo[LaunchVMReq, VMLaunch]{
	Method: "POST",
	Path:   "/api/vms/launch",
}
var ListVMLaunchesRequest = StaticRequestInfo[struct{}, []VMLaunch]{
	Method: "GET",
	Path:   "/api/vms/launches",
}
var GetVMLaunchRequest = StaticRequestInfo[struct{}, VMLaunch]{
	Method: "GET",
	Path:   "/api/vms/launch",
}
var CancelVMLaunchRequest = StaticRequestInfo[VMTargetReq, struct{}]{
	Method: "POST",
	Path:   "/api/vms/launch/cancel",
}

const SharedFolderContentPath = "/api/vms/shared-folder/content"

type UpdateVMReq struct {
	Name       string `json:"name"`
	VCPUs      uint   `json:"vcpus,omitempty"`
	MemoryMiB  uint   `json:"memoryMiB,omitempty"`
	StorageGiB uint64 `json:"storageGiB,omitempty"`
}

var UpdateVMRequest = StaticRequestInfo[UpdateVMReq, struct{}]{
	Method: "PATCH",
	Path:   "/api/vms/update",
}

var GetCloudflareTunnelTokenRequest = StaticRequestInfo[struct{}, []CloudflareTunnelIDorTokenResponse]{
	Method: "GET",
	Path:   "/api/tunnels/ids-and-tokens",
}

type CloudflareTunnelIDorTokenResponse struct {
	Type  string `json:"type"`  // "id" or "token"
	Value string `json:"value"` // the actual id or token
}

var GetPortsServicesRequest = StaticRequestInfo[struct{}, map[uint32]string]{ // port -> service name
	Method: "GET",
	Path:   "/api/ports-services",
}

var NoRequestData = struct{}{}

// network log: who the machine's services and containers exchange traffic with. The
// automation engine collects it, using Next as After the next time.

type NetworkLogReq struct {
	Boot  string `json:"boot"`  // from the last answer, as numbering starts over when the daemon restarts
	After uint64 `json:"after"` // the daemon forgets everything up to here
}

type NetworkLog struct {
	Problem string          `json:"problem,omitempty"` // why this machine can't record traffic
	Boot    string          `json:"boot"`
	Next    uint64          `json:"next"`
	More    bool            `json:"more"`    // ask again right away
	Dropped uint64          `json:"dropped"` // records lost since the daemon started, because nobody collected them
	Records []NetworkRecord `json:"records"`
}

const (
	WorkloadPod     = "pod"
	WorkloadService = "service"

	NetworkIn  = "in"
	NetworkOut = "out"
)

// NetworkWorkload is what traffic belongs to. Kind is empty if it's neither.
type NetworkWorkload struct {
	Kind      string `json:"kind"`
	Namespace string `json:"namespace,omitempty"`
	Name      string `json:"name"`              // the systemd unit or the pod
	PodUID    string `json:"pod_uid,omitempty"` // for finding the deployment
	Detail    string `json:"detail,omitempty"`  // what is known if it's neither, e.g. session-12.scope
}

// NetworkRecord adds up the traffic of equal connections: those opened in the minute from
// Bucket, or if Ongoing, what connections opened over an hour ago did in the hour from
// Bucket. Later records with the same values above the counts add to earlier ones.
type NetworkRecord struct {
	Bucket     int64           `json:"bucket"` // unix seconds
	Ongoing    bool            `json:"ongoing"`
	Workload   NetworkWorkload `json:"workload"`
	Direction  string          `json:"direction"`
	Protocol   string          `json:"protocol"`
	RemoteHost string          `json:"remote_host"` // empty if unknown
	RemoteIP   string          `json:"remote_ip"`
	Port       uint16          `json:"port"`  // the server's: here for incoming connections, there for outgoing ones
	Local      bool            `json:"local"` // stays on this machine

	// Tunnel is for traffic that cloudflared passes on. Incoming, it's what one visitor
	// (RemoteIP, empty if unknown) requested from PublicHost, counted by request instead of by
	// connection. Workload is empty if only the address it was passed on to is known: Target,
	// with Port. Outgoing, it's a connection of cloudflared itself that has no readable requests.
	// Listener is what it connects to, if that's a service or other process on this machine.
	Tunnel     bool            `json:"tunnel,omitempty"`
	PublicHost string          `json:"public_host,omitempty"`
	Target     string          `json:"target,omitempty"`
	Listener   NetworkWorkload `json:"listener,omitzero"`

	Connections uint64 `json:"connections"`
	Sent        uint64 `json:"sent"` // bytes
	Received    uint64 `json:"received"`
	FirstSeen   int64  `json:"first_seen"` // unix milliseconds
	LastSeen    int64  `json:"last_seen"`
}

var GetNetworkLogRequest = StaticRequestInfo[NetworkLogReq, NetworkLog]{
	Method: "GET",
	Path:   "/api/network-log",
}
