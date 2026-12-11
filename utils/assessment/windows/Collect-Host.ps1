<#
.SYNOPSIS
    Read-only assessment collector for a Windows host of tech-vm guests.

.DESCRIPTION
    Gathers the host facts a gap assessment needs: CPU and core classes, power
    and virtualisation settings, free space, VMware Workstation and its NAT
    network, the VM inventory with real and nominal disk sizes, the ISOs, and
    the SSH setup (config, keys, agent, PuTTY/WinSCP/VS Code agent use).

    Writes one bundle: collect.json (schema-versioned), collect.txt (summary)
    and raw\ (one file per command output). Rules, as for the guest collector
    (README.md in the parent directory):
      - Read-only. An elevated run adds BitLocker and Defender facts; without
        elevation those rows read "not-readable".
      - No secrets. Keys are reported as present, ACL and fingerprint. A final
        scan redacts any line that still looks like a secret.
      - Offline unless -Network. Never connects to the cosng hosts.

    Windows PowerShell 5.1 or PowerShell 7.

.PARAMETER Network
    Also test the hub port and ping the guests.

.PARAMETER Out
    Bundle directory. Default: <VmRoot>\_assessments\<yyyyMMdd>\<COMPUTERNAME>.

.PARAMETER VmRoot
    The VmRootPath of the vm-definitions. Default C:\local-data\k-vm.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\Collect-Host.ps1
#>
[CmdletBinding()]
param(
    [switch]$Network,
    [string]$Out,
    [string]$VmRoot = 'C:\local-data\k-vm'
)

$ErrorActionPreference = 'Continue'
# Bump on every change: patch for a fix, minor for a new check, major with Schema.
$CollectorVersion = '1.1.0'
$Schema = 'tech-vm.assessment.windows-host/1'
# The master copy in the share, through the VM's Samba share on S:.
$MasterCopy = 'S:\10.dev\10.repos\gh-dsfxn\tech-vm\utils\assessment\windows\Collect-Host.ps1'
$SelfSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $PSCommandPath).Hash.ToLower().Substring(0, 12)
$CollectorId = "Collect-Host $CollectorVersion (sha256 $SelfSha)"
$Statuses = @('ok', 'differs', 'missing', 'not-readable', 'warn', 'info', 'error')
$GuestIps = @('10.66.81.101', '10.66.82.102', '10.66.83.103')
$SshAliases = @('github-dsfxn', 'github-qf', 'github-tb', 'ssh.cosng.net', 'cosng-tunnel',
    'alp-aca-mic30.unix.cosng.net') + $GuestIps
$SshFields = @('user', 'hostname', 'identityfile', 'identitiesonly', 'forwardagent', 'proxyjump')

$Now = (Get-Date).ToUniversalTime()
$HostName = $env:COMPUTERNAME
if (-not $Out) { $Out = Join-Path $VmRoot ("_assessments\{0}\{1}" -f $Now.ToString('yyyyMMdd'), $HostName) }
if ((Test-Path $Out) -and (Get-ChildItem $Out -Force | Select-Object -First 1)) { $Out = $Out + $Now.ToString('-HHmmss') }
$RawDir = Join-Path $Out 'raw'
New-Item -ItemType Directory -Force -Path $RawDir | Out-Null

try {
    $IsAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
} catch { $IsAdmin = $false }
$Utf8 = New-Object System.Text.UTF8Encoding $false
$Items = New-Object System.Collections.Generic.List[object]

# -- secrets -------------------------------------------------------------------------
$KeyBlock = '(?s)-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----'
$SecretValue = '(?i)(password|passwd|passphrase|secret|token|apikey|api_key|api-key)(\s*[=:]\s*|\s*>\s*)(?!\$\{|\*\*\*)([^\s<"'']+)'
$SecretPatterns = @(
    '-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----',
    '(?i)<apikey>(?!\*\*\*)[^<]+</apikey>',
    '(?i)x-api-key:\s*(?!\*\*\*)\S+',
    '(?i)\b(password|passwd|token|secret|apikey)\b\s*[=:]\s*(?!\*\*\*|\$\{)[^\s''"]{8,}'
)

function Protect-Text([string]$Text) {
    $t = [regex]::Replace($Text, $KeyBlock, '[private key block removed]')
    return [regex]::Replace($t, $SecretValue, '$1$2***')
}

function Invoke-SecretScan([string]$Dir) {
    $hits = @()
    foreach ($f in Get-ChildItem -Path $Dir -Recurse -File) {
        $lines = [IO.File]::ReadAllLines($f.FullName)
        $changed = $false
        $inKey = $false
        for ($i = 0; $i -lt $lines.Length; $i++) {
            $line = $lines[$i]
            $startsKey = $line -match $SecretPatterns[0]
            $match = $inKey -or $startsKey
            if (-not $match) { foreach ($p in $SecretPatterns) { if ($line -match $p) { $match = $true; break } } }
            if ($match) {
                if ($startsKey -or -not $inKey) { $hits += ('{0}:{1}' -f $f.FullName.Substring($Dir.Length + 1), ($i + 1)) }
                $inKey = ($inKey -or $startsKey) -and -not ($line -match '-----END [A-Z0-9 ]*PRIVATE KEY-----')
                $lines[$i] = '[line redacted by secret scan]'
                $changed = $true
            }
        }
        if ($changed) { [IO.File]::WriteAllLines($f.FullName, $lines, $Utf8) }
    }
    return $hits
}

# -- bundle --------------------------------------------------------------------------
function Add-Finding([string]$Section, [string]$Check, [string]$Status, $Value, [string]$Note) {
    if ($Statuses -notcontains $Status) { throw "bad status $Status" }
    $item = [ordered]@{ section = $Section; check = $Check; status = $Status; value = $Value }
    if ($Note) { $item.note = $Note }
    $Items.Add([pscustomobject]$item)
}

function Write-Raw([string]$Name, $Text) {
    $s = ($Text | Out-String)
    [IO.File]::WriteAllText((Join-Path $RawDir $Name), (Protect-Text $s), $Utf8)
    return "raw\$Name"
}

function Invoke-Native([string]$Exe, [string[]]$Arguments) {
    # Output and exit code of a native command; stderr folded in as text.
    try {
        $out = & $Exe @Arguments 2>&1 | ForEach-Object { "$_" }
        return [pscustomobject]@{ Code = $LASTEXITCODE; Text = ($out -join "`n") }
    } catch {
        return [pscustomobject]@{ Code = -1; Text = $_.Exception.Message }
    }
}

function Format-GiB($Bytes) { if ($null -eq $Bytes) { 'n/a' } else { '{0:N2} GiB' -f ($Bytes / 1GB) } }

function Invoke-Section([string]$Name, [scriptblock]$Body) {
    Write-Host "    $Name"
    try { & $Body } catch { Add-Finding $Name 'collector-error' 'error' ($_.Exception.Message -split "`r?`n")[0] }
}

# Core classes from the CPU set API: EfficiencyClass is higher for P-cores.
$CpuSetSource = @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
public static class TechVmCpuSets {
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetSystemCpuSetInformation(IntPtr info, uint len, out uint returned, IntPtr process, uint flags);
    public static string Summary() {
        uint len;
        GetSystemCpuSetInformation(IntPtr.Zero, 0, out len, IntPtr.Zero, 0);
        if (len == 0) return "unavailable";
        IntPtr buf = Marshal.AllocHGlobal((int)len);
        try {
            if (!GetSystemCpuSetInformation(buf, len, out len, IntPtr.Zero, 0)) return "unavailable";
            var threads = new SortedDictionary<int, int>();
            var cores = new Dictionary<int, HashSet<int>>();
            int off = 0;
            while (off < len) {
                int size = Marshal.ReadInt32(buf, off);
                if (size <= 0) break;
                int group = Marshal.ReadInt16(buf, off + 12);
                int core = Marshal.ReadByte(buf, off + 15);
                int eff = Marshal.ReadByte(buf, off + 18);
                if (!threads.ContainsKey(eff)) { threads[eff] = 0; cores[eff] = new HashSet<int>(); }
                threads[eff]++;
                cores[eff].Add(group * 256 + core);
                off += size;
            }
            var parts = new List<string>();
            foreach (var k in threads.Keys)
                parts.Add(String.Format("efficiency class {0}: {1} cores, {2} threads", k, cores[k].Count, threads[k]));
            parts.Reverse();
            return String.Join("; ", parts.ToArray());
        } finally { Marshal.FreeHGlobal(buf); }
    }
}
'@

Write-Host "==> $CollectorId"
Write-Host "==> Collecting into $Out"

Invoke-Section 'collector' {
    Add-Finding 'collector' 'version' 'info' $CollectorId $PSCommandPath
    # A copy on C: goes stale when the share copy changes. Compare when S: is up.
    if ((Test-Path -LiteralPath $MasterCopy) -and ((Resolve-Path -LiteralPath $MasterCopy).Path -ne $PSCommandPath)) {
        $masterSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $MasterCopy).Hash.ToLower().Substring(0, 12)
        if ($masterSha -eq $SelfSha) {
            Add-Finding 'collector' 'master copy' 'ok' "same as $MasterCopy"
        } else {
            $mv = (Select-String -LiteralPath $MasterCopy -Pattern "^\`$CollectorVersion = '([^']+)'" | Select-Object -First 1).Matches.Groups[1].Value
            Add-Finding 'collector' 'master copy' 'warn' "this copy differs from the share copy (version $mv, sha256 $masterSha)" 'copy the share copy over this one and run again'
            Write-Warning "this copy differs from $MasterCopy (version $mv). Copy it over and run again."
        }
    } else {
        Add-Finding 'collector' 'master copy' 'info' 'S: is absent or this is the share copy: compare the version line with the README'
    }
}

Invoke-Section 'machine' {
    $os = Get-CimInstance Win32_OperatingSystem
    $cs = Get-CimInstance Win32_ComputerSystem
    $cpu = @(Get-CimInstance Win32_Processor)
    Add-Finding 'machine' 'hostname' 'info' $HostName
    Add-Finding 'machine' 'os' 'info' ('{0} {1} build {2}' -f $os.Caption, $os.Version, $os.BuildNumber)
    Add-Finding 'machine' 'cpu' 'info' (($cpu | ForEach-Object { $_.Name.Trim() }) -join '; ')
    Add-Finding 'machine' 'cores' 'info' ('{0} cores, {1} logical processors' -f
        ($cpu | Measure-Object NumberOfCores -Sum).Sum, ($cpu | Measure-Object NumberOfLogicalProcessors -Sum).Sum)
    try {
        if (-not ('TechVmCpuSets' -as [type])) { Add-Type -TypeDefinition $CpuSetSource -Language CSharp }
        $classes = [TechVmCpuSets]::Summary()
        $hybrid = ($classes -split ';').Count -gt 1
        Add-Finding 'machine' 'core-classes' 'info' $classes ($(if ($hybrid) { 'hybrid CPU (G-31)' } else { $null }))
    } catch { Add-Finding 'machine' 'core-classes' 'not-readable' ($_.Exception.Message -split "`r?`n")[0] }
    Add-Finding 'machine' 'memory' 'info' (Format-GiB $cs.TotalPhysicalMemory)
    Add-Finding 'machine' 'hypervisor-present' 'info' $cs.HypervisorPresent 'Hyper-V under Workstation (G-31)'
}

Invoke-Section 'power' {
    $scheme = Invoke-Native 'powercfg' @('/getactivescheme')
    Add-Finding 'power' 'active-scheme' 'info' $scheme.Text.Trim()
    $thr = Invoke-Native 'powercfg' @('/powerthrottling', 'list')
    if ($thr.Code -eq 0) {
        $raw = Write-Raw 'powerthrottling.txt' $thr.Text
        $vmx = $thr.Text -match 'vmware-vmx'
        Add-Finding 'power' 'throttling vmware-vmx' $(if ($vmx) { 'ok' } else { 'warn' }) $(if ($vmx) { 'listed' } else { 'not excluded' }) "G-31; $raw"
    } else {
        Add-Finding 'power' 'throttling vmware-vmx' 'not-readable' ($thr.Text.Trim() -split "`r?`n")[0] 'needs an elevated run on some builds'
    }
    try {
        $dg = Get-CimInstance -Namespace 'root\Microsoft\Windows\DeviceGuard' -ClassName Win32_DeviceGuard -ErrorAction Stop
        $vbs = @{ 0 = 'off'; 1 = 'enabled, not running'; 2 = 'running' }[[int]$dg.VirtualizationBasedSecurityStatus]
        Add-Finding 'power' 'vbs' $(if ($vbs -eq 'running') { 'warn' } else { 'info' }) $vbs ('services running: {0} (G-31)' -f ($dg.SecurityServicesRunning -join ','))
    } catch { Add-Finding 'power' 'vbs' 'not-readable' ($_.Exception.Message -split "`r?`n")[0] }
}

Invoke-Section 'disks' {
    foreach ($d in Get-CimInstance Win32_LogicalDisk | Where-Object { $_.DriveType -in 2, 3, 4 }) {
        $type = @{ 2 = 'removable'; 3 = 'fixed'; 4 = 'network' }[[int]$d.DriveType]
        $status = 'info'
        if ($d.DriveType -eq 3 -and $d.Size -and ($d.FreeSpace / $d.Size) -lt 0.15) { $status = 'warn' }
        Add-Finding 'disks' $d.DeviceID $status ('{0}, {1} free of {2}{3}' -f $type, (Format-GiB $d.FreeSpace),
            (Format-GiB $d.Size), $(if ($d.ProviderName) { ", $($d.ProviderName)" } else { '' })) 'G-33'
    }
    if (-not $IsAdmin) {
        Add-Finding 'disks' 'bitlocker' 'not-readable' 'needs an elevated run'
    } elseif (-not (Get-Command Get-BitLockerVolume -ErrorAction SilentlyContinue)) {
        Add-Finding 'disks' 'bitlocker' 'info' 'the BitLocker module is not installed'
    } else {
        # -ErrorAction Stop turns the module's own CIM errors into one catchable
        # error, so that nothing reaches the console. Windows editions without
        # the BitLocker WMI provider fail here with "Invalid class".
        try {
            foreach ($v in @(Get-BitLockerVolume -ErrorAction Stop)) {
                Add-Finding 'disks' "bitlocker $($v.MountPoint)" 'info' ('{0}, {1}' -f $v.ProtectionStatus, $v.VolumeStatus)
            }
        } catch {
            Add-Finding 'disks' 'bitlocker' 'info' ('not available: ' + ($_.Exception.Message -split "`r?`n")[0])
        }
    }
}

$VmwareDir = $null
$Vmrun = $null
$RunningVmx = @()
Invoke-Section 'vmware' {
    foreach ($key in 'HKLM:\SOFTWARE\WOW6432Node\VMware, Inc.\VMware Workstation', 'HKLM:\SOFTWARE\VMware, Inc.\VMware Workstation') {
        $p = Get-ItemProperty -Path $key -ErrorAction SilentlyContinue
        if ($p -and $p.InstallPath) { $script:VmwareDir = $p.InstallPath; break }
    }
    if (-not $script:VmwareDir) {
        foreach ($c in "${env:ProgramFiles(x86)}\VMware\VMware Workstation", "$env:ProgramFiles\VMware\VMware Workstation") {
            if (Test-Path $c) { $script:VmwareDir = $c; break }
        }
    }
    if (-not $script:VmwareDir) { Add-Finding 'vmware' 'workstation' 'missing' 'not installed'; return }
    $exe = Join-Path $script:VmwareDir 'vmware.exe'
    $ver = if (Test-Path $exe) { (Get-Item $exe).VersionInfo.ProductVersion } else { 'unknown' }
    Add-Finding 'vmware' 'workstation' 'info' "$ver at $($script:VmwareDir)"
    $vmxExe = @((Join-Path $script:VmwareDir 'x64\vmware-vmx.exe'), (Join-Path $script:VmwareDir 'vmware-vmx.exe')) |
        Where-Object { Test-Path $_ } | Select-Object -First 1
    Add-Finding 'vmware' 'vmware-vmx.exe' $(if ($vmxExe) { 'info' } else { 'missing' }) $vmxExe 'the path for powercfg /powerthrottling disable /path (G-31)'
    $script:Vmrun = Join-Path $script:VmwareDir 'vmrun.exe'
    if (Test-Path $script:Vmrun) {
        $list = Invoke-Native $script:Vmrun @('list')
        $script:RunningVmx = @($list.Text -split "`n" | Where-Object { $_ -match '\.vmx\s*$' } | ForEach-Object { $_.Trim() })
        Add-Finding 'vmware' 'running-vms' 'info' $script:RunningVmx
    }
    $nat = 'C:\ProgramData\VMware\vmnetnat.conf'
    if (Test-Path $nat) {
        $lines = Get-Content $nat | Where-Object { $_ -match '^\s*(ip|netmask)\s*=' } | ForEach-Object { $_.Trim() }
        Add-Finding 'vmware' 'vmnet8 nat' 'info' ($lines -join ', ') 'G-32'
    } else { Add-Finding 'vmware' 'vmnet8 nat' 'not-readable' $nat }
    foreach ($key in 'HKLM:\SOFTWARE\WOW6432Node\VMware, Inc.\VMnetLib\VMnetConfig\vmnet8', 'HKLM:\SOFTWARE\VMware, Inc.\VMnetLib\VMnetConfig\vmnet8') {
        $p = Get-ItemProperty -Path $key -ErrorAction SilentlyContinue
        if ($p) {
            $vals = $p.PSObject.Properties | Where-Object { $_.Name -notlike 'PS*' } | ForEach-Object { '{0} = {1}' -f $_.Name, ($_.Value -join ' ') }
            Add-Finding 'vmware' 'vmnet8 config' 'info' (Write-Raw 'vmnet8.txt' $vals) 'G-32'
            break
        }
    }
}

function Get-VmdkNominal([string]$Path) {
    # Sum of the extent sizes in the descriptor: embedded at the start of a
    # monolithicSparse file, or the whole file for a split or flat descriptor.
    # A running VM holds the file open for writing: share read and write so the
    # open does not collide with that, and return $null if VMware still refuses.
    try {
        $fs = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read,
            [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
    } catch { return $null }
    try {
        $buf = New-Object byte[] 65536
        $n = $fs.Read($buf, 0, $buf.Length)
        $text = [Text.Encoding]::ASCII.GetString($buf, 0, $n)
    } finally { $fs.Close() }
    $sum = 0
    foreach ($m in [regex]::Matches($text, '(?m)^RW\s+(\d+)\s+')) { $sum += [int64]$m.Groups[1].Value }
    if ($sum -gt 0) { return $sum * 512 } else { return $null }
}

Invoke-Section 'vms' {
    if (-not (Test-Path $VmRoot)) { Add-Finding 'vms' 'vm-root' 'missing' $VmRoot; return }
    foreach ($dir in Get-ChildItem -Path $VmRoot -Directory | Where-Object { $_.Name -notmatch '^_|^isos$' }) {
        $leftover = $dir.Name -match '\.(old|failed)$'
        # -Filter *.vmx also matches .vmxf on Windows (8.3 name matching), so
        # test the extension exactly.
        foreach ($vmx in Get-ChildItem -Path $dir.FullName -Filter *.vmx -File | Where-Object { $_.Extension -eq '.vmx' }) {
            $kv = @{}
            foreach ($line in Get-Content $vmx.FullName) {
                if ($line -match '^\s*([\w\.:]+)\s*=\s*"(.*)"\s*$') { $kv[$Matches[1]] = $Matches[2] }
            }
            $running = $script:RunningVmx -contains $vmx.FullName
            $name = $dir.Name
            Add-Finding 'vms' "$name state" $(if ($leftover -and $running) { 'warn' } elseif ($leftover) { 'differs' } else { 'info' }) `
                ('{0}{1}' -f $(if ($running) { 'running' } else { 'off' }), $(if ($leftover) { ', left from a rebuild' } else { '' }))
            Add-Finding 'vms' "$name shape" 'info' ('vcpus {0}, cores/socket {1}, memory {2} MB, firmware {3}, nic {4}, scsi {5}' -f
                $kv['numvcpus'], $kv['cpuid.coresPerSocket'], $kv['memsize'], $kv['firmware'], $kv['ethernet0.virtualDev'], $kv['scsi0.virtualDev']) 'G-30'
            $disks = $kv.Keys | Where-Object { $_ -match '^(scsi|sata|nvme)\d+:\d+\.fileName$' } | Sort-Object
            foreach ($k in $disks) {
                $file = $kv[$k]
                if ($file -notmatch '\.vmdk$') { continue }
                $path = if ([IO.Path]::IsPathRooted($file)) { $file } else { Join-Path $dir.FullName $file }
                if (-not (Test-Path $path)) { Add-Finding 'vms' "$name $k" 'missing' $file; continue }
                $base = [IO.Path]::GetFileNameWithoutExtension($path)
                # The descriptor and its -sNNN extents only: a prefix match would
                # also take another disk whose name starts with this one's.
                $pattern = '^' + [regex]::Escape($base) + '(-s\d{3})?\.vmdk$'
                $real = (Get-ChildItem -Path (Split-Path $path) -Filter '*.vmdk' -File |
                        Where-Object { $_.Name -match $pattern } | Measure-Object Length -Sum).Sum
                $nominal = Get-VmdkNominal $path
                $nomText = if ($null -ne $nominal) { '{0} nominal' -f (Format-GiB $nominal) }
                           elseif ($running) { 'nominal unknown (descriptor locked by the running VM)' }
                           else { 'nominal unknown (descriptor unreadable)' }
                Add-Finding 'vms' "$name $k" 'info' ('{0}: {1} on disk, {2}' -f $file, (Format-GiB $real), $nomText) 'G-35'
            }
            $snaps = @(Get-ChildItem -Path $dir.FullName -Filter *.vmsn -File).Count
            Add-Finding 'vms' "$name snapshots" $(if ($snaps) { 'warn' } else { 'ok' }) $snaps
            $shared = $kv.Keys | Where-Object { $_ -match '^sharedFolder\d+\.hostPath$' } | ForEach-Object { $kv[$_] }
            Add-Finding 'vms' "$name hgfs" 'info' (@($shared) -join ', ')
        }
    }
    $keep = Join-Path $VmRoot '_keep'
    if (Test-Path $keep) {
        Add-Finding 'vms' 'keep-bundles' 'warn' (@(Get-ChildItem $keep -Directory | ForEach-Object Name) -join ', ') 'delete after procedure 03 Part 5'
    }
}

Invoke-Section 'isos' {
    $isoDir = Join-Path $VmRoot 'isos'
    if (-not (Test-Path $isoDir)) { Add-Finding 'isos' 'iso-dir' 'missing' $isoDir; return }
    foreach ($f in Get-ChildItem -Path $isoDir -Recurse -File -Include *.iso) {
        Add-Finding 'isos' $f.FullName.Substring($isoDir.Length + 1) 'info' ('{0}, {1}' -f (Format-GiB $f.Length), $f.LastWriteTime.ToString('yyyy-MM-dd HH:mm'))
    }
    foreach ($f in Get-ChildItem -Path $isoDir -Recurse -File -Filter latest.txt) {
        Add-Finding 'isos' ('latest ' + $f.Directory.Name) 'info' ((Get-Content $f.FullName -Raw).Trim())
    }
}

function Test-KeyAcl([string]$Path) {
    # Identities other than the owner, SYSTEM and Administrators that can read
    # the key. Windows OpenSSH refuses a private key such an identity can read.
    $acl = Get-Acl -Path $Path
    $wide = $acl.Access | Where-Object {
        $_.AccessControlType -eq 'Allow' -and
        $_.IdentityReference.Value -notmatch 'SYSTEM$|\\Administrators$' -and
        $_.IdentityReference.Value -ne $acl.Owner
    } | ForEach-Object { $_.IdentityReference.Value }
    return @($wide | Sort-Object -Unique)
}

Invoke-Section 'ssh' {
    $ssh = @(Get-Command ssh -All -ErrorAction SilentlyContinue | ForEach-Object Source)
    if (-not $ssh) { Add-Finding 'ssh' 'ssh.exe' 'missing' 'no ssh on PATH'; return }
    $ver = Invoke-Native 'ssh' @('-V')
    Add-Finding 'ssh' 'ssh.exe' 'info' ('{0} ({1})' -f $ver.Text.Trim(), ($ssh -join '; ')) 'first is used; Windows OpenSSH is what VS Code uses'
    $cfg = Join-Path $env:USERPROFILE '.ssh\config'
    if (Test-Path $cfg) {
        Add-Finding 'ssh' 'config' 'info' ('sha256 ' + (Get-FileHash $cfg -Algorithm SHA256).Hash.Substring(0, 16).ToLower())
    } else { Add-Finding 'ssh' 'config' 'missing' $cfg }
    $files = @{}
    foreach ($alias in $SshAliases) {
        $g = Invoke-Native 'ssh' @('-G', $alias)
        $vals = [ordered]@{}
        foreach ($line in $g.Text -split "`n") {
            $parts = $line.Trim() -split ' ', 2
            if ($parts.Count -eq 2 -and $SshFields -contains $parts[0]) {
                if ($vals.Contains($parts[0])) { $vals[$parts[0]] = @($vals[$parts[0]]) + $parts[1] } else { $vals[$parts[0]] = $parts[1] }
            }
        }
        $status = 'info'; $note = $null
        if ($alias -match 'cosng') {
            if ($vals['identitiesonly'] -ne 'yes' -or $vals['forwardagent'] -ne 'no') { $status = 'warn'; $note = 'cosng needs identitiesonly yes and forwardagent no (G-10)' } else { $status = 'ok' }
        } elseif ($GuestIps -contains $alias -and $vals['forwardagent'] -ne 'no') { $status = 'warn'; $note = 'agent forwarded into the VM (G-15, D7)' }
        Add-Finding 'ssh' "ssh -G $alias" $status ([pscustomobject]$vals) $note
        foreach ($f in @($vals['identityfile'])) { if ($f) { $files[$f] = $true } }
    }
    foreach ($f in $files.Keys) {
        $path = $f -replace '^~', $env:USERPROFILE
        if (-not (Test-Path -LiteralPath $path)) {
            # ssh -G lists OpenSSH's default key names when no IdentityFile is set.
            if ($f -match '^~/\.ssh/id_(rsa|dsa|ecdsa|ecdsa_sk|ed25519|ed25519_sk|xmss)$') { continue }
            $note = if ($f -match '^/[a-zA-Z]/') { 'a Git-for-Windows path; Windows OpenSSH reads it differently (G-14)' } else { $null }
            Add-Finding 'ssh' "key $f" 'missing' 'not found' $note
            continue
        }
        $wide = Test-KeyAcl $path
        $onShare = $path -match '^[sS]:'
        $fp = Invoke-Native 'ssh-keygen' @('-l', '-f', $path)
        $status = if ($wide.Count -gt 0 -or $onShare) { 'warn' } else { 'ok' }
        $note = @()
        if ($wide.Count) { $note += 'readable by ' + ($wide -join ', ') }
        if ($onShare) { $note += 'on the VM share; absent while the VM is locked (G-14)' }
        Add-Finding 'ssh' "key $f" $status $(if ($fp.Code -eq 0) { $fp.Text.Trim() } else { 'present' }) ($note -join '; ')
    }
    $svc = Get-Service ssh-agent -ErrorAction SilentlyContinue
    Add-Finding 'ssh' 'ssh-agent service' 'info' $(if ($svc) { '{0}, {1}' -f $svc.Status, $svc.StartType } else { 'absent' })
    if ($svc -and $svc.Status -eq 'Running') {
        $keys = Invoke-Native 'ssh-add' @('-l')
        Add-Finding 'ssh' 'agent keys' 'info' (Write-Raw 'ssh-agent-keys.txt' $keys.Text) 'fingerprints only'
    }
    $pageant = Get-Process pageant -ErrorAction SilentlyContinue
    Add-Finding 'ssh' 'pageant' 'info' $(if ($pageant) { 'running' } else { 'not running' })
    foreach ($spec in @(@('putty', 'HKCU:\Software\SimonTatham\PuTTY\Sessions'), @('winscp', 'HKCU:\Software\Martin Prikryl\WinSCP 2\Sessions'))) {
        if (-not (Test-Path $spec[1])) { continue }
        foreach ($s in Get-ChildItem $spec[1]) {
            $p = Get-ItemProperty $s.PSPath
            $try = if ($null -ne $p.TryAgent) { [int]$p.TryAgent } else { 1 }
            $hostName = $p.HostName
            $status = if ($try -ne 0 -and $hostName -match 'cosng') { 'warn' } else { 'info' }
            Add-Finding 'ssh' ('{0} session {1}' -f $spec[0], [uri]::UnescapeDataString($s.PSChildName)) $status ('host {0}, try agent {1}' -f $hostName, $try) $(if ($status -eq 'warn') { 'clear "Attempt authentication using Pageant" (G-15)' } else { $null })
        }
    }
    $vsc = Join-Path $env:APPDATA 'Code\User\settings.json'
    if (Test-Path $vsc) {
        $text = Get-Content $vsc -Raw
        $m = [regex]::Match($text, '"remote\.SSH\.enableAgentForwarding"\s*:\s*(true|false)')
        $val = if ($m.Success) { $m.Groups[1].Value } else { 'default (true)' }
        Add-Finding 'ssh' 'vscode agent forwarding' $(if ($val -eq 'false') { 'ok' } else { 'warn' }) $val 'G-15, D7'
    }
}

Invoke-Section 'shares' {
    $maps = @(Get-SmbMapping -ErrorAction SilentlyContinue)
    foreach ($m in $maps) { Add-Finding 'shares' $m.LocalPath 'info' ('{0}, {1}' -f $m.RemotePath, $m.Status) }
    if (-not $maps) { Add-Finding 'shares' 'mappings' 'info' 'none' }
    Add-Finding 'shares' 'S:' 'info' $(if (Test-Path 'S:\') { 'present' } else { 'absent' })
}

Invoke-Section 'tooling' {
    foreach ($t in @(@('py', '--version'), @('python', '--version'), @('podman', '--version'), @('git', '--version'))) {
        if (Get-Command $t[0] -ErrorAction SilentlyContinue) {
            Add-Finding 'tooling' $t[0] 'info' ((Invoke-Native $t[0] @($t[1])).Text.Trim())
        } else { Add-Finding 'tooling' $t[0] 'missing' '' }
    }
    if (Get-Command podman -ErrorAction SilentlyContinue) {
        Add-Finding 'tooling' 'podman machine' 'info' (Write-Raw 'podman-machine.txt' (Invoke-Native 'podman' @('machine', 'list')).Text) 'ISO build host'
    }
    $copy = 'C:\local-data\tmp-scratch\tech-vm\02.vm-create'
    Add-Finding 'tooling' '02.vm-create copy' $(if (Test-Path $copy) { 'info' } else { 'missing' }) $copy
    $st = Get-Process syncthing -ErrorAction SilentlyContinue
    Add-Finding 'tooling' 'syncthing on windows' 'info' $(if ($st) { 'running' } else { 'not running' })
    if (-not $IsAdmin) {
        Add-Finding 'tooling' 'defender exclusion for VmRoot' 'not-readable' 'needs an elevated run'
    } elseif (-not (Get-Command Get-MpPreference -ErrorAction SilentlyContinue)) {
        Add-Finding 'tooling' 'defender exclusion for VmRoot' 'info' 'the Defender module is not installed'
    } else {
        # 0x800106ba means the Defender service is not running, which is normal
        # when another antivirus product is active.
        try {
            $ex = @((Get-MpPreference -ErrorAction Stop).ExclusionPath)
            $covered = $ex | Where-Object { $_ -and $VmRoot.StartsWith($_.TrimEnd('\'), [StringComparison]::OrdinalIgnoreCase) }
            Add-Finding 'tooling' 'defender exclusion for VmRoot' 'info' $(if ($covered) { 'yes' } else { 'no' })
        } catch {
            Add-Finding 'tooling' 'defender exclusion for VmRoot' 'info' ('Defender not readable (another antivirus?): ' + ($_.Exception.Message -split "`r?`n")[0])
        }
    }
}

if ($Network) {
    Invoke-Section 'network' {
        $t = Test-NetConnection -ComputerName 'sync.disfix.net' -Port 22000 -WarningAction SilentlyContinue
        Add-Finding 'network' 'hub port 22000' $(if ($t.TcpTestSucceeded) { 'ok' } else { 'warn' }) ('{0} -> {1}' -f $t.RemoteAddress, $t.TcpTestSucceeded)
        foreach ($ip in $GuestIps) {
            Add-Finding 'network' "ping $ip" 'info' (Test-Connection -ComputerName $ip -Count 1 -Quiet)
        }
    }
}

# -- output --------------------------------------------------------------------------
$meta = [ordered]@{
    schema = $Schema; collector_version = $CollectorVersion; collector_sha256 = $SelfSha; host = $HostName; collected_at = $Now.ToString('yyyy-MM-ddTHH:mm:ssZ')
    collector = $PSCommandPath; options = [ordered]@{ network = [bool]$Network; elevated = $IsAdmin; vm_root = $VmRoot }
}
$doc = [ordered]@{}
foreach ($k in $meta.Keys) { $doc[$k] = $meta[$k] }
$doc.items = $Items
[IO.File]::WriteAllText((Join-Path $Out 'collect.json'), ($doc | ConvertTo-Json -Depth 8), $Utf8)

$order = @{ 'warn' = 0; 'differs' = 1; 'missing' = 2; 'error' = 3; 'not-readable' = 4; 'ok' = 5; 'info' = 6 }
function Format-Item($i) {
    $v = if ($i.value -is [string] -or $null -eq $i.value -or $i.value -is [ValueType]) { "$($i.value)" } else { $i.value | ConvertTo-Json -Compress -Depth 4 }
    $n = if ($i.PSObject.Properties['note'] -and $i.note) { "  [$($i.note)]" } else { '' }
    return ('{0,12}  {1}/{2}: {3}{4}' -f $i.status, $i.section, $i.check, $v, $n)
}
$counts = $Statuses | ForEach-Object { $s = $_; $c = @($Items | Where-Object { $_.status -eq $s }).Count; if ($c) { "$s $c" } }
$lines = @("Assessment bundle: $HostName $($meta.collected_at)", "Collector $CollectorId", "Schema $Schema, elevated $IsAdmin, network $([bool]$Network)",
    ('Counts: ' + ($counts -join ', ')), '', '== Needs attention')
$lines += $Items | Where-Object { $order[$_.status] -le 4 } | Sort-Object { $order[$_.status] }, section | ForEach-Object { Format-Item $_ }
$lines += @('', '== All checks')
$section = $null
foreach ($i in $Items) {
    if ($i.section -ne $section) { $section = $i.section; $lines += "-- $section" }
    $lines += Format-Item $i
}
[IO.File]::WriteAllText((Join-Path $Out 'collect.txt'), (Protect-Text ($lines -join "`r`n")), $Utf8)

$hits = Invoke-SecretScan $Out
Write-Host ('==> ' + ($counts -join ', '))
if ($hits) { Write-Warning ('the secret scan redacted lines in: ' + ($hits -join ', ')) }
Write-Host "==> Summary: $(Join-Path $Out 'collect.txt')"
