# Connects this VM to its Mechanical Dinosaurs shared folder, now and at every sign-in.
# Run it in a normal (not administrator) PowerShell window, so the drive shows up in
# File Explorer. It asks for administrator rights for the one part that needs them.
$url = '@URL@'.TrimEnd('/')

if (-not (Get-Service WebClient -ErrorAction SilentlyContinue)) {
    Write-Host 'This Windows edition needs a feature first. In an administrator PowerShell, run:'
    Write-Host '    Install-WindowsFeature WebDAV-Redirector -Restart'
    Write-Host 'Then run this again.'
    return
}

# Start the network drive client with Windows, and raise its 50 MB file size limit to 4 GB.
$admin = @'
reg add HKLM\SYSTEM\CurrentControlSet\Services\WebClient\Parameters /v FileSizeLimitInBytes /t REG_DWORD /d 4294967295 /f
Set-Service WebClient -StartupType Automatic
Restart-Service WebClient -Force
'@
$encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($admin))
Start-Process powershell -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList '-NoProfile', '-EncodedCommand', $encoded

# "*" picks a free drive letter, starting from Z:
net use * $url /persistent:yes
if ($LASTEXITCODE -eq 0) {
    Write-Host 'The shared folder is ready. Look for the new drive in File Explorer.'
}
