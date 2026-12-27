# Ghost-ALICE OS Installer (PowerShell 7.6 or newer)
# Supports: Claude Code, Codex
# Usage (PowerShell execution-policy safe wrapper):
#   .\install.cmd                                  # Install to detected AI tools
#   .\install.cmd --prompt-platform                # Select AI tool interactively before installing
#   .\install.cmd task-router verification-before-completion    # Install selected core skills only
#   .\install.cmd --platform claude                # Install all skills to Claude Code
#   .\install.cmd --platform codex                 # Install all skills to Codex
#   .\install.cmd --platform codex --visibility dynamic
#   .\install.cmd --update-source                  # Stash source checkout local changes and fast-forward
#   .\install.cmd --uninstall                      # Full uninstall for all detected Ghost-ALICE managed footprint
#   .\install.cmd --platform codex --uninstall skill-evolution  # Remove selected core skills from one platform
#   .\install.cmd --list                           # List available skills
#   .\install.cmd --status                         # Show current install status
#   .\install.cmd --help                           # Show every command and option
# Where .ps1 script execution is already allowed, .\install.ps1 takes the same arguments.
#
# This shell checks for PowerShell 7.6 or newer, sets UTF-8 console I/O, finds (or installs)
# Python 3.11+ and runs the installer cli, which owns the options, the commands and the
# install order. The file keeps Windows PowerShell 5.1 syntax, so that Windows
# PowerShell 5.1 reaches the version check below and prints the requirement.

function Assert-PowerShellBaseline {
    param($Version)
    if ($Version.Major -gt 7 -or ($Version.Major -eq 7 -and $Version.Minor -ge 6)) {
        return
    }
    [Console]::Error.WriteLine(("[ERROR] PowerShell 7.6 or newer is required (this is PowerShell {0})." -f $Version))
    [Console]::Error.WriteLine("  Install it: winget install --id Microsoft.PowerShell --exact")
    [Console]::Error.WriteLine("  Then re-run: .\install.cmd")
    exit 1
}

Assert-PowerShellBaseline -Version $PSVersionTable.PSVersion
$ErrorActionPreference = "Stop"

# ── UTF-8 console I/O ─────────────────────────────────────
# Best effort: a host without a console keeps its own encodings.
$Utf8NoBom = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = $Utf8NoBom
try { [Console]::OutputEncoding = $Utf8NoBom } catch { $null = $_ }
try { [Console]::InputEncoding = $Utf8NoBom } catch { $null = $_ }
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
# The installer names this command in its help and hints.

# ── Messages for the Python runtime step only ─────────────
function Write-Info { param([string]$Message) Write-Host ("[INFO] " + $Message) -ForegroundColor Cyan }
function Write-Ok { param([string]$Message) Write-Host ("[OK] " + $Message) -ForegroundColor Green }
function Write-Warn { param([string]$Message) Write-Host ("[WARN] " + $Message) -ForegroundColor Yellow }
function Write-Err { param([string]$Message) [Console]::Error.WriteLine("[ERROR] " + $Message) }

# ── Python 3.11+ runtime ──────────────────────────────────
function Get-WindowsAppExecLinkProvider {
    param(
        [string]$PythonExe,
        $Item
    )
    if ([System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT) {
        try {
            if (-not ("GhostAlice.Win32ReparseReader" -as [type])) {
                $reparseReaderSource = @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

namespace GhostAlice {
    public static class Win32ReparseReader {
        private const uint FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004;
        private const uint OPEN_EXISTING = 3;
        private const uint FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000;
        private const uint FILE_FLAG_BACKUP_SEMANTICS = 0x02000000;
        private const uint FSCTL_GET_REPARSE_POINT = 0x000900A8;
        private const uint IO_REPARSE_TAG_APPEXECLINK = 0x8000001B;

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern IntPtr CreateFileW(
            string lpFileName,
            uint dwDesiredAccess,
            uint dwShareMode,
            IntPtr lpSecurityAttributes,
            uint dwCreationDisposition,
            uint dwFlagsAndAttributes,
            IntPtr hTemplateFile
        );

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool DeviceIoControl(
            IntPtr hDevice,
            uint dwIoControlCode,
            IntPtr lpInBuffer,
            uint nInBufferSize,
            byte[] lpOutBuffer,
            uint nOutBufferSize,
            out uint lpBytesReturned,
            IntPtr lpOverlapped
        );

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool CloseHandle(IntPtr hObject);

        public static string ReadAppExecLinkProvider(string path) {
            if (string.IsNullOrEmpty(path)) {
                return null;
            }
            IntPtr invalid = new IntPtr(-1);
            IntPtr handle = CreateFileW(
                path,
                0,
                FILE_SHARE_ALL,
                IntPtr.Zero,
                OPEN_EXISTING,
                FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS,
                IntPtr.Zero
            );
            if (handle == IntPtr.Zero || handle == invalid) {
                return null;
            }
            try {
                byte[] buffer = new byte[16384];
                uint returned = 0;
                bool ok = DeviceIoControl(
                    handle,
                    FSCTL_GET_REPARSE_POINT,
                    IntPtr.Zero,
                    0,
                    buffer,
                    (uint)buffer.Length,
                    out returned,
                    IntPtr.Zero
                );
                if (!ok || returned < 12) {
                    return null;
                }
                uint tag = BitConverter.ToUInt32(buffer, 0);
                ushort dataLen = BitConverter.ToUInt16(buffer, 4);
                if (tag != IO_REPARSE_TAG_APPEXECLINK || dataLen < 4 || (uint)(8 + dataLen) > returned) {
                    return null;
                }
                int textByteCount = dataLen - 4;
                if ((textByteCount % 2) != 0) {
                    textByteCount -= 1;
                }
                if (textByteCount <= 0) {
                    return null;
                }
                string decoded = Encoding.Unicode.GetString(buffer, 12, textByteCount);
                string[] rawParts = decoded.Split(new char[] { '\0' }, StringSplitOptions.RemoveEmptyEntries);
                List<string> fields = new List<string>();
                foreach (string part in rawParts) {
                    string trimmed = part.Trim();
                    if (trimmed.Length > 0) {
                        fields.Add(trimmed);
                    }
                }
                return fields.Count > 0 ? string.Join(" | ", fields.ToArray()) : null;
            } finally {
                CloseHandle(handle);
            }
        }
    }
}
'@
                Add-Type -TypeDefinition $reparseReaderSource -ErrorAction Stop | Out-Null
            }
            $reparseProvider = [GhostAlice.Win32ReparseReader]::ReadAppExecLinkProvider($PythonExe)
            if ($reparseProvider) {
                return [string]$reparseProvider
            }
        } catch {
            $null = $_
        }
    }
    if ($Item -and $Item.PSObject.Properties["LinkTarget"] -and $Item.LinkTarget) {
        return [string]$Item.LinkTarget
    }
    if ($Item -and $Item.PSObject.Properties["Target"] -and $Item.Target) {
        $targetText = (@($Item.Target) -join " | ").Trim()
        if ($targetText) { return $targetText }
    }
    if ([System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT) {
        try {
            if ((Get-Command Get-AppxPackage -ErrorAction SilentlyContinue) -and (Get-Command Get-AppxPackageManifest -ErrorAction SilentlyContinue)) {
                $leaf = [System.IO.Path]::GetFileName($PythonExe.Replace('/', '\')).ToLowerInvariant()
                $providers = @()
                foreach ($pkgPattern in @("Microsoft.DesktopAppInstaller", "PythonSoftwareFoundation.Python*")) {
                    foreach ($pkg in @(Get-AppxPackage -Name $pkgPattern -ErrorAction SilentlyContinue)) {
                        if (-not $pkg) { continue }
                        try {
                            $manifest = Get-AppxPackageManifest -Package $pkg.PackageFullName -ErrorAction Stop
                        } catch {
                            return $null
                        }
                        foreach ($node in @($manifest.SelectNodes("//*[local-name()='ExecutionAlias']"))) {
                            if (-not $node) { continue }
                            $aliasAttr = $node.GetAttribute("Alias")
                            if ($aliasAttr -and $aliasAttr.ToLowerInvariant() -eq $leaf) {
                                $appNode = $node.SelectSingleNode("ancestor::*[local-name()='Application'][1]")
                                $appId = if ($appNode) { $appNode.GetAttribute("Id") } else { "" }
                                $appExe = if ($appNode) { $appNode.GetAttribute("Executable") } else { "" }
                                $providers += ("{0} | {1} | {2}" -f $pkg.Name, $appId, $appExe)
                            }
                        }
                    }
                }
                # Multiple packages can declare the same alias. Only a unique provider is useful.
                if ($providers.Count -eq 1) {
                    return $providers[0]
                }
            }
        } catch {
            $null = $_
        }
    }
    return $null
}

function Test-WindowsStorePythonAlias {
    param([string]$PythonExe, [ref]$UnknownAlias)
    if (-not $PythonExe) { return $false }
    $normalized = $PythonExe.Replace('/', '\')
    $leaf = [System.IO.Path]::GetFileName($normalized).ToLowerInvariant()
    $isPythonCandidate = ($leaf -eq "python.exe" -or $leaf -eq "python3.exe" -or $leaf -like "python3.*.exe" -or $leaf -like "python3*.exe")
    if (-not $isPythonCandidate) {
        return $false
    }
    if ($normalized.ToLowerInvariant().IndexOf("\microsoft\windowsapps\") -lt 0) {
        return $false
    }
    try {
        $item = Get-Item -LiteralPath $PythonExe -Force -ErrorAction Stop
    } catch {
        if ($UnknownAlias) { $UnknownAlias.Value = $true }
        return $true
    }
    $isReparse = (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
    $isAppExecLink = $false
    if ($item.PSObject.Properties["LinkType"] -and $item.LinkType -eq "AppExeCLink") {
        $isAppExecLink = $true
    }
    if (-not ($isReparse -or $isAppExecLink -or $item.Length -eq 0)) {
        return $false
    }
    $provider = Get-WindowsAppExecLinkProvider -PythonExe $PythonExe -Item $item
    if (-not $provider) {
        if ($UnknownAlias) { $UnknownAlias.Value = $true }
        return $true
    }
    $providerLower = ([string]$provider).ToLowerInvariant()
    if ($providerLower.Contains("microsoft.desktopappinstaller") -or
        $providerLower.Contains("desktopappinstaller") -or
        $providerLower.Contains("pythonredirector") -or
        $providerLower.Contains("appinstallerpythonredirector")) {
        return $true
    }
    if ($providerLower.Contains("pythonsoftwarefoundation.python")) {
        return $false
    }
    if ($UnknownAlias) { $UnknownAlias.Value = $true }
    return $true
}

function Test-ReadOnlyDiagnosticRequest {
    param([object[]]$Arguments)
    if (-not $Arguments -or $Arguments.Count -eq 0) {
        return $false
    }
    $normalizedArgs = @()
    foreach ($argument in $Arguments) {
        $text = ([string]$argument).TrimEnd(":").ToLowerInvariant()
        $normalizedArgs += $text
        switch -Exact ($text) {
            "--check-commands" { return $true }
            "--dry-run"        { return $true }
            "--doctor"      { return $true }
            "-doctor"       { return $true }
            "--status"      { return $true }
            "-status"       { return $true }
            "-s"            { return $true }
            "--help"        { return $true }
            "-help"         { return $true }
            "-h"            { return $true }
            "--list"        { return $true }
            "-list"         { return $true }
            "-l"            { return $true }
            "--list-addons" { return $true }
            "-list-addons"  { return $true }
            "-listaddons"   { return $true }
        }
    }
    $index = 0
    if ($index -lt $normalizedArgs.Count -and $normalizedArgs[$index] -eq "--management-entry") {
        $index++
    }
    $valueFlags = @("--platform", "-p", "--merged-checkout", "--addon-source", "--addon-id", "--addon-tag", "--visibility", "--agent-visibility")
    $switchFlags = @("--verbose", "-v", "--auto", "-a", "--prompt-platform", "--skip-source-health", "--local-source", "--adopt-source", "--addon-skip", "--cleanup-pending", "--update-source")
    while ($index -lt $normalizedArgs.Count) {
        if ($valueFlags -contains $normalizedArgs[$index]) {
            if ($index + 1 -ge $normalizedArgs.Count) { return $true }
            $index += 2
        } elseif ($switchFlags -contains $normalizedArgs[$index]) {
            $index++
        } else {
            break
        }
    }
    if (($index + 1) -lt $normalizedArgs.Count -and $normalizedArgs[$index] -eq "gateway" -and
        $normalizedArgs[$index + 1] -in @("launcher", "detach")) {
        return ($normalizedArgs -notcontains "--apply" -and $normalizedArgs -notcontains "--confirm")
    }
    if (($index + 1) -lt $normalizedArgs.Count -and $normalizedArgs[$index] -eq "project") {
        $projectAction = $normalizedArgs[$index + 1]
        if ($projectAction -eq "status" -or $projectAction -eq "doctor") {
            return $true
        }
    }
    return $false
}

function Test-Python311OrNewer {
    param([string]$PythonExe)
    if (-not $PythonExe) { return $false }
    if ((Get-Command Test-WindowsStorePythonAlias -ErrorAction SilentlyContinue) -and (Test-WindowsStorePythonAlias -PythonExe $PythonExe)) {
        return $false
    }
    try {
        & $PythonExe -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' *> $null
    } catch {
        return $false
    }
    return ($LASTEXITCODE -eq 0)
}

function Get-PythonVersionKey {
    param([string]$PythonExe)
    if (-not (Test-Python311OrNewer $PythonExe)) { return $null }
    $versionCode = 'import sys; v=sys.version_info; print(str(v.major).zfill(3)+chr(46)+str(v.minor).zfill(3)+chr(46)+str(v.micro).zfill(3))'
    $version = & $PythonExe -c $versionCode 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    return $version
}

function Find-PythonExe {
    param([ref]$UnknownAlias)
    $candidates = @()
    foreach ($cmd in @("python3", "python")) {
        $found = @(Get-Command $cmd -All -ErrorAction SilentlyContinue)
        foreach ($entry in $found) {
            if ($entry.Source) { $candidates += $entry.Source }
        }
    }
    $candidates += @(Get-Command "python3*" -CommandType Application -ErrorAction SilentlyContinue | ForEach-Object { $_.Source })
    $pythonRoots = @()
    if ($env:LOCALAPPDATA) { $pythonRoots += (Join-Path $env:LOCALAPPDATA "Programs\Python") }
    if ($env:ProgramFiles) { $pythonRoots += $env:ProgramFiles }
    if (${env:ProgramFiles(x86)}) { $pythonRoots += ${env:ProgramFiles(x86)} }
    foreach ($root in $pythonRoots) {
        if (-not $root) { continue }
        $candidates += @(Get-ChildItem -Path (Join-Path $root "Python*\python.exe") -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName })
    }

    $bestPath = $null
    $bestVersion = $null
    foreach ($candidate in @($candidates | Select-Object -Unique)) {
        if (Test-WindowsStorePythonAlias -PythonExe $candidate -UnknownAlias $UnknownAlias) { continue }
        $version = Get-PythonVersionKey $candidate
        if (-not $version) { continue }
        if (-not $bestVersion -or ([string]::CompareOrdinal($version, $bestVersion) -gt 0)) {
            $bestVersion = $version
            $bestPath = $candidate
        }
    }
    return $bestPath
}

function Install-PythonRuntime {
    Write-Info "Python 3.11+ not found; trying to install Python automatically."

    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if ($winget) {
        Write-Info "winget install --id Python.Python.3 --exact"
        & $winget.Source install --id Python.Python.3 --exact --accept-package-agreements --accept-source-agreements
        return ($LASTEXITCODE -eq 0)
    }

    $choco = Get-Command choco -ErrorAction SilentlyContinue
    if ($choco) {
        Write-Info "choco install python -y"
        & $choco.Source install python -y
        return ($LASTEXITCODE -eq 0)
    }

    $scoop = Get-Command scoop -ErrorAction SilentlyContinue
    if ($scoop) {
        Write-Info "scoop install python"
        & $scoop.Source install python
        return ($LASTEXITCODE -eq 0)
    }

    Write-Warn "No supported Python installer was found."
    return $false
}

function Initialize-PythonRuntimeForInstall {
    param([object[]]$Arguments = @())
    $unknownAlias = $false
    $py = Find-PythonExe -UnknownAlias ([ref]$unknownAlias)
    if ($py) { return $py }
    if ($unknownAlias) {
        Write-Err "Cannot verify the Windows Python alias provider. Automatic setup is skipped. Select a working Python 3.11+ runtime."
        return $null
    }
    if (Test-ReadOnlyDiagnosticRequest -Arguments $Arguments) {
        Write-Err "Python 3.11+ is required. Automatic setup is skipped for read-only diagnostic commands."
        Write-Info "On Windows, run winget install --id Python.Python.3 --exact, then rerun .\install.cmd."
        return $null
    }
    if ($env:GHOST_ALICE_PREREQUISITES_SHOWN -ne '1') {
        $notice = Join-Path $PSScriptRoot '_shared/installer/prerequisites.txt'
        Write-Info (Get-Content -LiteralPath $notice -Raw -Encoding UTF8).Trim()
        $env:GHOST_ALICE_PREREQUISITES_SHOWN = '1'
    }
    if (Install-PythonRuntime) {
        $py = Find-PythonExe
        if ($py) {
            Write-Ok "Python is ready"
            return $py
        }
    }
    Write-Err "Python 3.11+ is required. Automatic setup did not produce a working Python 3.11+ runtime."
    Write-Info "On Windows, run winget install --id Python.Python.3 --exact, then rerun .\install.cmd."
    return $null
}

# ── Arguments ─────────────────────────────────────────────
function ConvertTo-InstallerArgument {
    param([object[]]$Arguments)
    # The parameter names of the earlier install.ps1, written PowerShell style, become the
    # cli flags; -Skills disappears and its skill names follow as they are. Every other
    # argument, the cli's own --flags included, passes through unchanged and in order.
    $PowerShellParameterFlags = @{
        "-Skills"           = ""
        "-Platform"         = "--platform"
        "-PromptPlatform"   = "--prompt-platform"
        "-Auto"             = "--auto"
        "-List"             = "--list"
        "-Status"           = "--status"
        "-Doctor"           = "--doctor"
        "-Uninstall"        = "--uninstall"
        "-Force"            = "--force"
        "-CleanupPending"   = "--cleanup-pending"
        "-Addon"            = "--addon"
        "-AddonSource"      = "--addon-source"
        "-AddonTag"         = "--addon-tag"
        "-AddonSkip"        = "--addon-skip"
        "-ListAddons"       = "--list-addons"
        "-AgentVisibility"  = "--visibility"
        "-Visibility"       = "--visibility"
        "-UpdateSource"     = "--update-source"
        "-SkipSourceHealth" = "--skip-source-health"
        "-DestinationFile"  = "--destination-file"
        "-Help"             = "--help"
    }
    $converted = @()
    foreach ($argument in $Arguments) {
        $text = [string]$argument
        $name = $text.TrimEnd(":")
        if ($text.StartsWith("-") -and -not $text.StartsWith("--") -and $PowerShellParameterFlags.ContainsKey($name)) {
            if ($PowerShellParameterFlags[$name]) { $converted += $PowerShellParameterFlags[$name] }
            continue
        }
        $converted += $text
    }
    return ,$converted
}

# ── Run the installer ─────────────────────────────────────
$installerArguments = ConvertTo-InstallerArgument -Arguments $args
$python = Initialize-PythonRuntimeForInstall -Arguments $installerArguments
if (-not $python) {
    exit 1
}
$entry = Join-Path -Path $PSScriptRoot -ChildPath "_shared/installer/cli.py"
# Use an extended path for the Python entrypoint on hosts with the legacy MAX_PATH policy.
if ($IsWindows -and $entry.Length -ge 260 -and -not $entry.StartsWith('\\?\')) {
    if ($entry.StartsWith('\\')) {
        $entry = '\\?\UNC\' + $entry.Substring(2)
    } else {
        $entry = '\\?\' + $entry
    }
}
if (-not (Test-Path -LiteralPath $entry -PathType Leaf)) {
    Write-Err "This installer's files are incomplete: $entry is missing. Run the repair from a Ghost-ALICE checkout that holds the same Core files."
    exit 1
}
& $python $entry @installerArguments
exit $LASTEXITCODE
