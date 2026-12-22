package shares

import _ "embed"

// These scripts run inside the VM, never on the host. The daemon only sends them.

//go:embed setup/linux.sh
var linuxSetup string

//go:embed setup/windows.ps1
var windowsSetup string
