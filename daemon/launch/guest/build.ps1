# Runs once in the VM that a Windows image is made from, at its first login: installs the
# drivers, makes Windows log in by itself, and shuts the VM down.
$ErrorActionPreference = 'Stop'
$cd = Split-Path -Parent $MyInvocation.MyCommand.Path
$reportUrl = (Get-Content -Raw "$cd\report-url.txt").Trim()

function Report([string]$text) {
    & curl.exe -fsS --max-time 10 --data-binary $text $reportUrl | Out-Null
    return $LASTEXITCODE -eq 0
}

try {
    # network, display and other drivers, from the virtio-win CD
    $tools = Get-Volume | Where-Object DriveLetter |
        ForEach-Object { "$($_.DriveLetter):\virtio-win-guest-tools.exe" } |
        Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $tools) { throw 'the virtio-win CD has no virtio-win-guest-tools.exe' }
    $setup = Start-Process -Wait -PassThru $tools -ArgumentList '/install', '/quiet', '/norestart'
    if ($setup.ExitCode -notin 0, 3010) { throw "installing the drivers failed ($($setup.ExitCode))" }

    New-Item -Force -ItemType Directory C:\ProgramData\md | Out-Null
    Copy-Item "$cd\start.ps1" C:\ProgramData\md\start.ps1

    # The account gets an empty password: Windows then refuses to use it over the network,
    # and there is nothing to type here. Windows Server has to be told to allow one.
    secedit /export /cfg C:\Windows\Temp\policy.inf | Out-Null
    (Get-Content C:\Windows\Temp\policy.inf) -replace 'PasswordComplexity = 1', 'PasswordComplexity = 0' `
        -replace 'MinimumPasswordLength = \d+', 'MinimumPasswordLength = 0' | Set-Content C:\Windows\Temp\policy.inf
    secedit /configure /db C:\Windows\Temp\policy.sdb /cfg C:\Windows\Temp\policy.inf /areas SECURITYPOLICY | Out-Null
    Set-LocalUser -Name md -Password (New-Object System.Security.SecureString) -PasswordNeverExpires $true

    $winlogon = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon'
    Set-ItemProperty $winlogon AutoAdminLogon '1'
    Set-ItemProperty $winlogon DefaultUserName 'md'
    Set-ItemProperty $winlogon DefaultPassword ''
    Remove-ItemProperty $winlogon AutoLogonCount -ErrorAction SilentlyContinue

    # start.ps1 runs at every login, until it has done its work once
    $action = New-ScheduledTaskAction -Execute powershell.exe `
        -Argument '-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File C:\ProgramData\md\start.ps1'
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User md
    $principal = New-ScheduledTaskPrincipal -UserId md -LogonType Interactive -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 12)
    Register-ScheduledTask -Force -TaskName md-start -Action $action -Trigger $trigger -Principal $principal -Settings $settings | Out-Null

    # nothing that gets in the way: sleep, the network question, Server Manager
    powercfg /hibernate off
    powercfg /change monitor-timeout-ac 0
    powercfg /change standby-timeout-ac 0
    New-Item -Force 'HKLM:\SYSTEM\CurrentControlSet\Control\Network\NewNetworkWindowOff' | Out-Null
    if (Test-Path 'HKLM:\SOFTWARE\Microsoft\ServerManager') {
        Set-ItemProperty 'HKLM:\SOFTWARE\Microsoft\ServerManager' DoNotOpenServerManagerAtLogon 1 -Type DWord
    }
} catch {
    $message = "state failed`nmessage setting up Windows failed: $($_.Exception.Message)"
    while (-not (Report $message)) { Start-Sleep 5 }
    exit 1
}

# the image isn't used unless this arrives, so keep trying
while (-not (Report 'state ready')) { Start-Sleep 5 }
shutdown.exe /s /t 5
