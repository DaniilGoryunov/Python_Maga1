param(
    [ValidateSet("after_compute", "after_save")][string]$Point = "after_compute",
    [string]$Base = "http://localhost:8040",
    [string]$Student = "change-me-student-01"
)
$ErrorActionPreference = "Stop"
$h = @{ Authorization = "Bearer $Student" }
$sid = "crash-" + [guid]::NewGuid().ToString("N").Substring(0, 8)

Write-Host "1) Перезапуск API с точкой аварии $Point"
$env:SCHOOL_CRASH_POINT = $Point
docker compose up -d --force-recreate --wait api | Out-Null

$body = @{ schema_version = 1; submission_id = $sid; student_id = "student-01"; assignment_id = "assignment-01";
    submitted_at = "2026-12-14T12:00:00+03:00"; text = "demo"; code = "def solve():`n    return 1`n";
    template_id = $null; ai_declaration = @{ used = $false; tool = $null; purpose = $null; verified_by_student = $true } } |
    ConvertTo-Json -Compress
Invoke-RestMethod -Method Post "$Base/submissions" -Headers $h -Body $body -ContentType "application/json" | Out-Null
$job = Invoke-RestMethod -Method Post "$Base/submissions/$sid/analysis" -Headers $h `
    -Body (@{ analyzer_id = "length"; idempotency_key = "$sid-k" } | ConvertTo-Json) -ContentType "application/json"
Start-Sleep 3
Write-Host "2) Процесс API завершился:"; docker compose ps -a api --format "{{.Name}} {{.Status}}"

Write-Host "3) Обычный перезапуск: startup-проход восстановления"
$env:SCHOOL_CRASH_POINT = ""
docker compose up -d --force-recreate --wait api | Out-Null
Start-Sleep 2
docker compose logs api | Select-String -Pattern "simulated_crash|ack_recovered|requeued_after_crash|$($job.job_id)" |
    Select-Object -Last 8 | ForEach-Object { $_.Line }

Write-Host "4) Итог задания, попытки и отчёты:"
Invoke-RestMethod "$Base/jobs/$($job.job_id)" -Headers $h | Select-Object job_id, status | Format-List
Invoke-RestMethod "$Base/jobs/$($job.job_id)/attempts" -Headers $h | Format-Table
$reports = @(Invoke-RestMethod "$Base/submissions/$sid/reports" -Headers $h | ForEach-Object { $_ })
"канонических отчётов: $($reports.Count)"
