# Create the shared folder for the iPad and open the firewall (Private networks only).
# Run as administrator:
#   powershell -ExecutionPolicy Bypass -File scripts\create_share.ps1 -Path "D:\Subs"
#
# -AllowHotspot: also allow SMB (TCP 445) and the autosub port from the Windows
#   Mobile Hotspot subnet only (default 192.168.137.0/24), whatever network profile
#   Windows gives the hotspot adapter (usually Public / unidentified).
# -DisableHotspot: remove those hotspot rules again.
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Path,
    [string]$ShareName = 'Subs',
    [int]$Port = 8765,
    [string]$User = "$env:USERDOMAIN\$env:USERNAME",
    [switch]$AllowHotspot,
    [switch]$DisableHotspot,
    [string]$HotspotSubnet = '192.168.137.0/24'
)

$ErrorActionPreference = 'Stop'

# Language-independent id of the "File and Printer Sharing" firewall group.
$FileSharingGroup = '@FirewallAPI.dll,-28502'
$PortRuleName = "autosub-http-$Port"

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "This script must run as administrator (right-click Start > Terminal (Admin))." -ForegroundColor Red
    exit 1
}

# 1. Folder and NTFS permission ----------------------------------------------
$Path = [IO.Path]::GetFullPath($Path)
if (-not (Test-Path $Path)) {
    New-Item -ItemType Directory -Path $Path | Out-Null
    Write-Host "Created folder $Path"
}
& icacls $Path /grant "${User}:(OI)(CI)F" | Out-Null
if ($LASTEXITCODE -ne 0) { throw "icacls failed to grant $User access to $Path" }
Write-Host "NTFS: $User has full control of $Path"

# 2. SMB share -----------------------------------------------------------------
$existing = Get-SmbShare -Name $ShareName -ErrorAction SilentlyContinue
if ($existing) {
    if ([IO.Path]::GetFullPath($existing.Path).TrimEnd('\') -ne $Path.TrimEnd('\')) {
        throw "A share named '$ShareName' already points to $($existing.Path). Use -ShareName to pick another name."
    }
    Write-Host "Share '$ShareName' already exists for $Path"
    $access = Get-SmbShareAccess -Name $ShareName
    if (-not ($access | Where-Object { $_.AccountName -eq $User -and $_.AccessRight -eq 'Full' })) {
        Grant-SmbShareAccess -Name $ShareName -AccountName $User -AccessRight Full -Force | Out-Null
        Write-Host "Granted $User full access to the share"
    }
    foreach ($entry in $access) {
        if ($entry.AccountName -eq 'Everyone' -or $entry.AccountName -match '\\Everyone$') {
            Revoke-SmbShareAccess -Name $ShareName -AccountName $entry.AccountName -Force | Out-Null
            Write-Host "Removed $($entry.AccountName) from the share"
        }
    }
} else {
    New-SmbShare -Name $ShareName -Path $Path -FullAccess $User -Description 'autosub videos and subtitles' | Out-Null
    Write-Host "Shared $Path as \\$env:COMPUTERNAME\$ShareName (only $User)"
}

# 3. Firewall: File and Printer Sharing on Private networks --------------------
$rules = Get-NetFirewallRule -Group $FileSharingGroup -ErrorAction SilentlyContinue |
    Where-Object { ($_.Profile.ToString() -split ',\s*') -contains 'Private' -or $_.Profile.ToString() -eq 'Any' }
if (-not $rules) {
    Write-Host "Warning: no firewall rules found in group $FileSharingGroup" -ForegroundColor Yellow
} else {
    $rules | Enable-NetFirewallRule
    Write-Host "Firewall: enabled $(@($rules).Count) File and Printer Sharing rule(s) for Private networks"
}

# 4. Firewall: autosub HTTP port, Private networks only -----------------------
Get-NetFirewallRule -Name $PortRuleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -Name $PortRuleName -DisplayName "autosub HTTP (TCP $Port)" `
    -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow -Profile Private | Out-Null
Write-Host "Firewall: TCP $Port allowed on Private networks"

# 5. Firewall: Mobile Hotspot clients (optional) ---------------------------------
$HotspotRules = @(
    @{ Name = 'autosub-hotspot-smb'; Display = 'autosub hotspot SMB (TCP 445)'; Port = 445 },
    @{ Name = "autosub-hotspot-http-$Port"; Display = "autosub hotspot HTTP (TCP $Port)"; Port = $Port }
)
if ($AllowHotspot -or $DisableHotspot) {
    Get-NetFirewallRule -Name 'autosub-hotspot-*' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
}
if ($AllowHotspot -and -not $DisableHotspot) {
    foreach ($r in $HotspotRules) {
        New-NetFirewallRule -Name $r.Name -DisplayName $r.Display -Direction Inbound -Protocol TCP `
            -LocalPort $r.Port -RemoteAddress $HotspotSubnet -Action Allow -Profile Any | Out-Null
    }
    Write-Host "Firewall: TCP 445 and $Port allowed from Mobile Hotspot clients ($HotspotSubnet) only"
    Write-Host "  Turn on: Settings > Network & internet > Mobile hotspot. PC address on the hotspot: 192.168.137.1"
} elseif ($DisableHotspot) {
    Write-Host "Firewall: Mobile Hotspot rules removed"
}

# 6. Network profile check -----------------------------------------------------
$profiles = Get-NetConnectionProfile -ErrorAction SilentlyContinue
foreach ($p in $profiles) {
    $color = if ($p.NetworkCategory -eq 'Public') { 'Yellow' } else { 'Green' }
    Write-Host "Network '$($p.Name)' ($($p.InterfaceAlias)): $($p.NetworkCategory)" -ForegroundColor $color
    if ($p.NetworkCategory -eq 'Public') {
        Write-Host "  This network is Public: the iPad cannot reach the share over it. Set it to Private, or use Tailscale or the Mobile Hotspot (-AllowHotspot)." -ForegroundColor Yellow
    }
}
Write-Host "Done." -ForegroundColor Green
