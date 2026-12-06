# Create (or reset) a local account used only to open the share from the iPad.
# Useful when Windows signs in with a Microsoft account + PIN only, where the
# Microsoft account password is often rejected over SMB.
# Run as administrator:
#   powershell -ExecutionPolicy Bypass -File scripts\add_share_user.ps1 -Path "D:\Subs"
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Path,
    [string]$Name = 'ipad',
    [string]$ShareName = 'Subs'
)

$ErrorActionPreference = 'Stop'

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "This script must run as administrator." -ForegroundColor Red
    exit 1
}
$Path = [IO.Path]::GetFullPath($Path)
if (-not (Get-SmbShare -Name $ShareName -ErrorAction SilentlyContinue)) {
    throw "Share '$ShareName' does not exist. Run scripts\create_share.ps1 first."
}

function Get-PlainText([Security.SecureString]$secure) {
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
}

# 1. Password (typed here, never shown or stored in a file) -------------------
while ($true) {
    $pw1 = Read-Host "Choose a password for local account '$Name' (input hidden)" -AsSecureString
    $pw2 = Read-Host "Type it again" -AsSecureString
    $a = Get-PlainText $pw1
    $b = Get-PlainText $pw2
    if ($a.Length -lt 6) { Write-Host "Use at least 6 characters." -ForegroundColor Yellow; continue }
    if ($a -ne $b) { Write-Host "The two passwords differ, try again." -ForegroundColor Yellow; continue }
    break
}
$a = $null; $b = $null

# 2. Account --------------------------------------------------------------------
$user = Get-LocalUser -Name $Name -ErrorAction SilentlyContinue
if ($user) {
    Set-LocalUser -Name $Name -Password $pw1 -PasswordNeverExpires $true
    Enable-LocalUser -Name $Name
    Write-Host "Local account '$Name' existed: password reset"
} else {
    New-LocalUser -Name $Name -Password $pw1 -FullName 'autosub iPad' `
        -Description 'autosub: iPad access to the share' `
        -PasswordNeverExpires -UserMayNotChangePassword | Out-Null
    Write-Host "Created local account '$Name'"
}
# Members of the built-in Users group (SID S-1-5-32-545, name differs by language)
$usersGroup = Get-LocalGroup -SID 'S-1-5-32-545'
if (-not (Get-LocalGroupMember -Group $usersGroup -Member $Name -ErrorAction SilentlyContinue)) {
    Add-LocalGroupMember -Group $usersGroup -Member $Name
}

# Hide it from the Windows sign-in screen
$hideKey = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\SpecialAccounts\UserList'
New-Item -Path $hideKey -Force | Out-Null
New-ItemProperty -Path $hideKey -Name $Name -Value 0 -PropertyType DWord -Force | Out-Null
Write-Host "Hidden from the sign-in screen"

# 3. Share and folder permissions ------------------------------------------------
$account = "$env:COMPUTERNAME\$Name"
Grant-SmbShareAccess -Name $ShareName -AccountName $account -AccessRight Full -Force | Out-Null
& icacls $Path /grant "${account}:(OI)(CI)M" | Out-Null
if ($LASTEXITCODE -ne 0) { throw "icacls failed for $account on $Path" }
Write-Host "Share '$ShareName' and folder ${Path}: '$Name' can read, write and delete"

Write-Host ""
Write-Host "On the iPad (Files app / VLC / Infuse) sign in with:" -ForegroundColor Green
Write-Host "  User name: $Name"
Write-Host "  Password:  the one you just typed"
Write-Host "  (if refused, try user name $account)"
