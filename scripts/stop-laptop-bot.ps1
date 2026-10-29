# Останавливает бота на этом ноутбуке (окно start.bat и его python), если он запущен.
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$venv = Join-Path $root '.venv'
$all = @(Get-CimInstance Win32_Process)
$bot = @($all | Where-Object {
    $_.ExecutablePath -and $_.ExecutablePath.StartsWith($venv, [StringComparison]::OrdinalIgnoreCase) -and
    $_.CommandLine -like '*main.py*'
})
$ids = @()
foreach ($p in $bot) {
    $ids += $p.ProcessId
    # cmd.exe, в котором крутится цикл start.bat (иначе он перезапустит бота)
    $ids += @($all | Where-Object { $_.ProcessId -eq $p.ParentProcessId -and $_.Name -eq 'cmd.exe' } | ForEach-Object { $_.ProcessId })
    # настоящий python.exe, который запускает лаунчер из .venv
    $ids += @($all | Where-Object { $_.ParentProcessId -eq $p.ProcessId } | ForEach-Object { $_.ProcessId })
}
$ids = @($ids | Where-Object { $_ } | Sort-Object -Unique)
foreach ($id in $ids) { Stop-Process -Id $id -Force -ErrorAction SilentlyContinue }
if ($ids.Count -gt 0) { Write-Output 'Бот на ноутбуке остановлен.' } else { Write-Output 'Бот на ноутбуке не был запущен.' }
