<#
Stores one secret for scripts/implement.ps1, encrypted with Windows DPAPI: only this Windows user on this PC can
read it back. Run it yourself; the value is never shown or logged.

  # reuse the key stored for review-agent
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\secret.ps1 -Name AGENT_ANTHROPIC_API_KEY -CopyFromReviewAgent
  # paste a value: the implement-agent GitHub token, the progress channel's webhook
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\secret.ps1 -Name IMPL_GITHUB_TOKEN
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\secret.ps1 -Name SLACK_WEBHOOK_URL

Names:
  AGENT_ANTHROPIC_API_KEY  the Anthropic API key (review-agent: AGENT_ANTHROPIC_API_KEY)
  IMPL_GITHUB_TOKEN          its OWN fine-grained token on the target repo only: Contents read/write, Pull requests
                             read/write, Issues read, Metadata read. Never copied from review-agent: its
                             TARGET_REPO_TOKEN is read-only on purpose and must stay that way.
  SLACK_WEBHOOK_URL          incoming webhook of the implement-agent progress channel (https://hooks.slack.com/...)
-Remove deletes a stored secret.
#>
param(
    [string]$Name = '',
    [string]$Root = (Join-Path $env:USERPROFILE 'implement-agent-local'),
    [string]$ReviewAgentRoot = (Join-Path $env:USERPROFILE 'review-agent-local'),
    [switch]$CopyFromReviewAgent,
    [switch]$Remove
)
# implement-agent name -> review-agent name
$ReviewAgentNames = @{ 'AGENT_ANTHROPIC_API_KEY' = 'AGENT_ANTHROPIC_API_KEY'; 'IMPL_GITHUB_TOKEN' = ''; 'SLACK_WEBHOOK_URL' = 'SLACK_WEBHOOK_URL' }

function Invoke-IaSecret([string]$Name, [string]$Root, [string]$ReviewAgentRoot, [switch]$CopyFromReviewAgent, [switch]$Remove) {
    $dir = Join-Path $Root 'secrets'
    $file = Join-Path $dir "$Name.xml"
    if ($Remove) {
        Remove-Item -LiteralPath $file -ErrorAction SilentlyContinue
        return "$Name removed"
    }
    New-Item -ItemType Directory -Force $dir | Out-Null
    if ($CopyFromReviewAgent) {
        if (-not $ReviewAgentNames[$Name]) { return "$Name is not shared with review-agent (its GitHub token is read-only); paste a separate write token instead" }
        $from = Join-Path $ReviewAgentRoot "secrets\$($ReviewAgentNames[$Name]).xml"
        if (-not (Test-Path -LiteralPath $from)) { return "Not found: $from" }
        Copy-Item -LiteralPath $from -Destination $file -Force
        return "$Name copied from review-agent's $($ReviewAgentNames[$Name]) to $file (DPAPI, this Windows user only)"
    }
    $value = Read-Host -AsSecureString -Prompt "Paste $Name"
    if ($value.Length -eq 0) { return 'Nothing entered; nothing saved.' }
    $value | Export-Clixml -LiteralPath $file
    return "$Name saved to $file (DPAPI, this Windows user only)"
}

if ($MyInvocation.InvocationName -ne '.') {
    if (-not $ReviewAgentNames.ContainsKey($Name)) { Write-Host 'Give -Name AGENT_ANTHROPIC_API_KEY | IMPL_GITHUB_TOKEN | SLACK_WEBHOOK_URL'; exit 2 }
    Write-Host (Invoke-IaSecret $Name $Root $ReviewAgentRoot -CopyFromReviewAgent:$CopyFromReviewAgent -Remove:$Remove)
}
