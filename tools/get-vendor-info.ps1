# Copies only the config files out of vendor.img into vendor-info.zip.
# Put this next to vendor.img, right-click it and choose "Run with PowerShell".
param(
    [string]$Image = (Join-Path $PSScriptRoot "vendor.img"),
    [string]$Tool = "",
    [switch]$NoPause
)
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$url = "https://github.com/sekaiacg/erofs-tools/releases/download/v1.9.4-261112/erofs-tools-v1.9.4-gf36cadb5-261112-Cygwin_x86_64.zip"
$sha = "6df4e2c29a1ad1dc681c4bb02c0f4ae3986a5090638b5e2ad246fbf59c272504"
try {
    if (-not (Test-Path -LiteralPath $Image)) { throw "Not found: $Image" }
    $Image = (Resolve-Path -LiteralPath $Image).Path
    $dir = Split-Path -Parent $Image

    $head = New-Object byte[] 1084
    $fs = [IO.File]::OpenRead($Image); [void]$fs.Read($head, 0, 1084); $fs.Close()
    if ([BitConverter]::ToString($head, 1024, 4) -ne "E2-E1-F5-E0") {
        $kind = "unknown"
        if ([BitConverter]::ToString($head, 0, 4) -eq "3A-FF-26-ED") { $kind = "Android sparse" }
        elseif ([BitConverter]::ToString($head, 1080, 2) -eq "53-EF") { $kind = "ext4" }
        throw "This image is not EROFS (format: $kind). Send Claude this message."
    }

    if (-not $Tool) {
        $tmp = Join-Path ([IO.Path]::GetTempPath()) "erofs-tools"
        New-Item -ItemType Directory -Force -Path $tmp | Out-Null
        $zip = Join-Path $tmp "tools.zip"
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Write-Host "Downloading the extractor..."
        Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing
        if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $sha) { throw "Download checksum mismatch" }
        Expand-Archive -LiteralPath $zip -DestinationPath $tmp -Force
        $Tool = Join-Path $tmp "extract.erofs.exe"
    }

    Push-Location -LiteralPath $dir
    $name = Split-Path -Leaf $Image
    $ErrorActionPreference = "Continue"
    foreach ($p in "/build.prop", "/etc/selinux", "/etc/vintf", "/etc/init", "/etc/fstab.qcom") {
        Write-Host "Reading $p"
        & $Tool -i $name -X $p -x -f -o vendor-info | Out-Null
        if ($LASTEXITCODE -ne 0) { Write-Warning "could not read $p" }
    }
    $ErrorActionPreference = "Stop"
    if (-not (Test-Path -LiteralPath "vendor-info")) { throw "Nothing was extracted" }
    Compress-Archive -Path (Join-Path "vendor-info" "*") -DestinationPath "vendor-info.zip" -Force
    Remove-Item -Recurse -Force -LiteralPath "vendor-info"
    Pop-Location
    Write-Host "Done. Upload this file to the chat: $(Join-Path $dir 'vendor-info.zip')"
}
catch {
    Write-Host "ERROR: $($_.Exception.Message)" -ForegroundColor Red
    if (-not $NoPause) { Read-Host "Press Enter to close" }
    exit 1
}
if (-not $NoPause) { Read-Host "Press Enter to close" }
