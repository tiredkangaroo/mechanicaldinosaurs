package launch

import (
	"crypto/rand"
	_ "embed"
	"encoding/base64"
	"encoding/json"
	"net/url"
	"path"
	"path/filepath"
	"strconv"
	"strings"
	"unicode"
)

//go:embed guest/launch.sh
var launchScript string

//go:embed guest/desktop.sh
var desktopScript string

//go:embed guest/autounattend.xml
var windowsAnswers string

//go:embed guest/build.ps1
var windowsBuildScript string

//go:embed guest/start.ps1
var windowsStartScript string

const guestDir = "/usr/local/lib/md/"

// The user everything runs as. It has no password (a blank one on Windows), so it can
// only be used at the VM's own screen, where it is logged in already.
const guestUser = "md"

const autologinConfig = `[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin ` + guestUser + ` --noclear %I $TERM
`

type cloudFile struct {
	Path        string `json:"path"`
	Permissions string `json:"permissions"`
	Encoding    string `json:"encoding"`
	Content     string `json:"content"`
}

func newCloudFile(path, permissions, content string) cloudFile {
	return cloudFile{path, permissions, "b64", base64.StdEncoding.EncodeToString([]byte(content))}
}

// linuxSeed is the CD cloud-init sets a Linux VM up from.
func linuxSeed(hostname, instanceID string, files []cloudFile, command []string) (map[string][]byte, error) {
	files = append(files, newCloudFile("/etc/systemd/system/getty@tty1.service.d/50-md.conf", "0644", autologinConfig))
	config, err := json.MarshalIndent(map[string]any{
		"hostname":         hostname,
		"manage_etc_hosts": true,
		"ssh_pwauth":       false,
		"users": []map[string]any{{
			"name": guestUser, "shell": "/bin/bash", "lock_passwd": true, "sudo": "ALL=(ALL) NOPASSWD:ALL",
		}},
		"write_files": files,
		"runcmd":      [][]string{command},
	}, "", " ")
	if err != nil {
		return nil, err
	}
	metadata, err := json.Marshal(map[string]string{"instance-id": instanceID, "local-hostname": hostname})
	if err != nil {
		return nil, err
	}
	return map[string][]byte{ // JSON is YAML too
		"user-data": append([]byte("#cloud-config\n"), config...),
		"meta-data": metadata,
	}, nil
}

// launchSeed is the CD for a VM that was launched with files to download.
func launchSeed(img image, name, instanceID, reportURL string, urls []string) (map[string][]byte, error) {
	list := ""
	for _, u := range urls {
		list += u + "\t" + fileName(u) + "\n"
	}
	if img.Family == windows {
		return map[string][]byte{
			"report-url.txt":    []byte(reportURL),
			"urls.txt":          []byte(strings.ReplaceAll(list, "\n", "\r\n")),
			"computer-name.txt": []byte(windowsComputerName(name)),
		}, nil
	}
	return linuxSeed(hostname(name), instanceID, []cloudFile{
		newCloudFile(guestDir+"launch.sh", "0755", launchScript),
		newCloudFile(guestDir+"urls", "0644", list),
	}, []string{"/bin/bash", guestDir + "launch.sh", reportURL})
}

// buildSeed is the CD for the VM an image is made in.
func buildSeed(img image, instanceID, reportURL string) (map[string][]byte, error) {
	if img.Family == windows {
		// meets Windows Server's rules for passwords; it is replaced during the build
		password := "Aa1-" + rand.Text()
		return map[string][]byte{
			"autounattend.xml": []byte(strings.NewReplacer(
				"@INDEX@", strconv.Itoa(img.source.WindowsIndex), "@PASSWORD@", password,
			).Replace(windowsAnswers)),
			"build.ps1":      []byte(windowsBuildScript),
			"start.ps1":      []byte(windowsStartScript),
			"report-url.txt": []byte(reportURL),
		}, nil
	}
	// in a unit of its own, because it resets cloud-init, which can't be running then
	return linuxSeed("desktop", instanceID, []cloudFile{
		newCloudFile(guestDir+"desktop.sh", "0755", desktopScript),
	}, []string{
		"systemd-run", "--unit=md-desktop", "--property=StandardOutput=journal+console",
		"/bin/bash", guestDir + "desktop.sh", reportURL,
	})
}

// fileName is the file name in a URL, or "" if it doesn't have one that can be used.
func fileName(raw string) string {
	u, err := url.Parse(raw)
	if err != nil || strings.HasSuffix(u.Path, "/") {
		return ""
	}
	name := path.Base(u.EscapedPath())
	if decoded, err := url.PathUnescape(name); err == nil {
		name = decoded
	}
	name = strings.Map(func(r rune) rune {
		if !unicode.IsPrint(r) || strings.ContainsRune(`<>:"/\|?*`, r) { // what Windows doesn't allow
			return '_'
		}
		return r
	}, strings.ToValidUTF8(name, "_"))
	return strings.Trim(name, ". ")
}

func hostname(name string) string {
	return strings.Trim(strings.ReplaceAll(strings.ToLower(name), ".", "-"), "-")
}

// windowsComputerName is at most 15 letters, digits and hyphens, and not only digits.
func windowsComputerName(name string) string {
	name = hostname(name)
	if strings.Trim(name, "0123456789") == "" {
		name = "vm-" + name
	}
	if len(name) > 15 {
		name = name[:15]
	}
	return strings.Trim(name, "-")
}

func (m *Manager) seedPath(name string, img image) string {
	// the VM's page shows this file's name as the VM's boot image
	return filepath.Join(m.launchDir(name), img.key()+".iso")
}
