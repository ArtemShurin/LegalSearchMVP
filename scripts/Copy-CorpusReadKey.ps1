param([Parameter(Mandatory=$true)][string]$Server)
$ErrorActionPreference = 'Stop'
$key = ssh -i "$HOME/.ssh/legalsearch_corpus" -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o BatchMode=yes "root@$Server" 'grep ^READ_KEY= /opt/legal-corpus/.env | cut -d= -f2'
if ($LASTEXITCODE -or $key -isnot [string] -or $key -notmatch '^[a-f0-9]{64}$') {
    throw 'Unable to retrieve read-only key'
}
Set-Clipboard -Value $key
Remove-Variable key
Write-Host 'Read-only key copied. Clear your clipboard after use.'
