# Runs when a new Windows VM logs in for the first time: downloads the files it was
# launched with, shows them, and says so.
$done = 'C:\ProgramData\md\done'
if (Test-Path $done) { exit }
$cd = Get-Volume -FileSystemLabel cidata -ErrorAction SilentlyContinue | Where-Object DriveLetter | Select-Object -First 1
if (-not $cd) { exit }
$cd = "$($cd.DriveLetter):"
$reportUrl = (Get-Content -Raw "$cd\report-url.txt").Trim()
$results = @()

function Report([string]$state) {
    $body = New-TemporaryFile
    [IO.File]::WriteAllText($body, ((@("state $state") + $script:results) -join "`n"))
    & curl.exe -fsS --max-time 10 --retry 5 --retry-delay 2 --retry-connrefused --data-binary "@$body" $reportUrl | Out-Null
    Remove-Item $body
}

# the network can take a moment to come up
for ($i = 0; $i -lt 60; $i++) {
    if (Get-NetIPAddress -AddressFamily IPv4 -PrefixOrigin Dhcp -ErrorAction SilentlyContinue) { break }
    Start-Sleep 1
}
Report 'downloading'

# use the whole disk, which can be larger than the image's
$largest = (Get-PartitionSupportedSize -DriveLetter C).SizeMax
if ($largest -gt (Get-Partition -DriveLetter C).Size + 1MB) { Resize-Partition -DriveLetter C -Size $largest }

$downloads = "$env:USERPROFILE\Downloads"
New-Item -Force -ItemType Directory $downloads | Out-Null
$index = 0
foreach ($line in Get-Content -Encoding UTF8 "$cd\urls.txt") {
    $url, $name = $line -split "`t" # the name in the URL, decoded
    $part = New-Item -ItemType Directory "$downloads\.part-$index"
    # the server can give another name
    $saveAs = '--remote-name', '--remote-header-name'
    if (-not $name) { $saveAs = '--output', 'download' }
    Push-Location $part
    $problem = & curl.exe -fsSL --globoff --proto '=http,https' --proto-redir '=http,https' --retry 5 --retry-delay 3 `
        --retry-connrefused --connect-timeout 30 --speed-limit 1 --speed-time 60 @saveAs -- $url 2>&1 | Select-Object -Last 1
    $failed = $LASTEXITCODE -ne 0
    Pop-Location
    $file = Get-ChildItem -Force $part | Select-Object -First 1
    if ($failed -or -not $file) {
        $results += "file $index failed $problem"
    } else {
        $wanted = $file.Name
        if ($wanted -eq (($url -split '[?#]')[0] -split '/')[-1]) { $wanted = $name }
        $target = $wanted
        for ($n = 2; Test-Path -LiteralPath "$downloads\$target"; $n++) { $target = "$n-$wanted" }
        Move-Item -LiteralPath $file.FullName "$downloads\$target"
        $results += "file $index ok $target"
    }
    Remove-Item -Recurse -Force -LiteralPath $part
    $index++
    Report 'downloading'
}

New-Item -Force $done | Out-Null
explorer.exe $downloads
Report 'ready'
Rename-Computer -Force -NewName (Get-Content -Raw "$cd\computer-name.txt").Trim() # from the next restart
