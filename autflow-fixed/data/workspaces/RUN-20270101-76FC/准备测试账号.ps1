param(
    [string]$BaseUrl = '',
    [string]$PlatformPassword = 'Passw0rd!'
)

$ErrorActionPreference = 'Stop'

function Invoke-TicketApi {
    param([string]$Method, [string]$Path, $Payload = $null)
    $request = @{
        Uri = $BaseUrl.TrimEnd('/') + $Path
        Method = $Method
        WebSession = $script:TicketTestSession
        TimeoutSec = 15
    }
    if ($null -ne $Payload) {
        $request.ContentType = 'application/json; charset=utf-8'
        $request.Body = [Text.Encoding]::UTF8.GetBytes(($Payload | ConvertTo-Json -Depth 8 -Compress))
    }
    Invoke-RestMethod @request
}

if (-not $BaseUrl) {
    try {
        $service = Invoke-RestMethod 'http://127.0.0.1:8010/api/runs/RUN-20270101-76FC/service' -TimeoutSec 5
        if ($service.running -and $service.url) { $BaseUrl = $service.url }
    } catch {
        # A manually started application uses port 8000 by default.
    }
    if (-not $BaseUrl) { $BaseUrl = 'http://127.0.0.1:8000' }
}

$script:TicketTestSession = New-Object Microsoft.PowerShell.Commands.WebRequestSession
$null = Invoke-TicketApi 'POST' '/api/auth/login' @{
    tenant_id = ''
    username = 'platform_admin'
    password = $PlatformPassword
}

$existingTenants = @( (Invoke-TicketApi 'GET' '/api/tenants').items )
$accountRows = @()
foreach ($tenantId in @('demo-test-a', 'demo-test-b')) {
    if (-not ($existingTenants | Where-Object { $_.id -eq $tenantId })) {
        $null = Invoke-TicketApi 'POST' '/api/tenants' @{ tenant_id = $tenantId; name = $tenantId }
    }
    $users = @( (Invoke-TicketApi 'GET' "/api/tenants/$tenantId/users").items )
    foreach ($account in @(
        @{ username = 'admin'; role = 'tenant_admin' },
        @{ username = 'agent1'; role = 'agent' },
        @{ username = 'agent2'; role = 'agent' },
        @{ username = 'employee1'; role = 'employee' },
        @{ username = 'employee2'; role = 'employee' }
    )) {
        $created = $false
        if (-not ($users | Where-Object { $_.username -eq $account.username })) {
            $null = Invoke-TicketApi 'POST' "/api/tenants/$tenantId/users" @{
                username = $account.username
                role = $account.role
                password = 'Passw0rd!'
            }
            $created = $true
        }
        $accountRows += [PSCustomObject]@{
            Tenant = $tenantId
            Username = $account.username
            Role = $account.role
            Status = $(if ($created) { 'Created' } else { 'Already exists; password unchanged' })
        }
    }
}

Write-Host "Application: $BaseUrl"
Write-Host 'New test accounts use password: Passw0rd!'
$accountRows | Format-Table -AutoSize
Write-Host 'No tickets were created or deleted. Existing accounts and passwords were preserved.'
