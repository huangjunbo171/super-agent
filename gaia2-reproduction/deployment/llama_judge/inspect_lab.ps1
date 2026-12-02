# Run ON lab-pc only after SSH access is restored. Read-only; no downloads or installs.
[CmdletBinding()]
param([string]$OutputPath)
$ErrorActionPreference = 'Stop'
$computer = Get-CimInstance Win32_ComputerSystem
$os = Get-CimInstance Win32_OperatingSystem
$processors = @(Get-CimInstance Win32_Processor)
$report = [ordered]@{
    collected_at_utc = [DateTime]::UtcNow.ToString('o')
    os = $os.Caption
    os_version = $os.Version
    powershell = $PSVersionTable.PSVersion.ToString()
    ram_total_gib = [math]::Round($computer.TotalPhysicalMemory / 1GB, 2)
    ram_free_gib = [math]::Round($os.FreePhysicalMemory * 1KB / 1GB, 2)
    cpu = @($processors | Select-Object Name, NumberOfCores, NumberOfLogicalProcessors)
    disks = @(Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3' | ForEach-Object {
        [ordered]@{ drive = $_.DeviceID; size_gib = [math]::Round($_.Size / 1GB, 2); free_gib = [math]::Round($_.FreeSpace / 1GB, 2) }
    })
    gpu = @()
    nvidia_smi_status = 'not_found'
    wsl_distributions = @()
    wsl_status = 'not_found'
}
if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
    $gpuLines = @(& nvidia-smi --query-gpu=index,name,memory.total,memory.free,driver_version --format=csv,noheader,nounits 2>&1)
    if ($LASTEXITCODE -eq 0) {
        $report.nvidia_smi_status = 'ok'
        $report.gpu = @($gpuLines | ConvertFrom-Csv -Header index,name,total_mib,free_mib,driver | ForEach-Object {
            [ordered]@{ index = [int]$_.index; name = $_.name.Trim(); total_mib = [int]$_.total_mib; free_mib = [int]$_.free_mib; driver = $_.driver.Trim() }
        })
    } else { $report.nvidia_smi_status = 'query_failed' }
}
if (Get-Command wsl.exe -ErrorAction SilentlyContinue) {
    $wslLines = @(& wsl.exe --list --verbose 2>&1)
    if ($LASTEXITCODE -eq 0) {
        $report.wsl_status = 'listed'
        $report.wsl_distributions = @($wslLines | ForEach-Object { "$_" -replace "`0", '' })
    } else { $report.wsl_status = 'query_failed' }
}
$json = $report | ConvertTo-Json -Depth 6
if ($OutputPath) {
    $target = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputPath)
    $stream = [System.IO.File]::Open($target, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write)
    try {
        $writer = New-Object System.IO.StreamWriter($stream, (New-Object System.Text.UTF8Encoding($false)))
        try { $writer.WriteLine($json) } finally { $writer.Dispose() }
    } finally { $stream.Dispose() }
}
$json
