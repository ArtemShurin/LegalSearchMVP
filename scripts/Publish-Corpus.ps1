param(
    [Parameter(Mandatory=$true)][string]$Server,
    [switch]$Password,
    [switch]$Resume,
    [switch]$PrepareOnly
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$out = Join-Path $root '.venv/corpus-export'
New-Item -Path $out -ItemType Directory -Force | Out-Null
$container = 'legal-export-' + [guid]::NewGuid().ToString('N')
$volume = 'legalsearch_qdrant_data'
if (!$Resume) {
    $image = docker inspect legalsearch-qdrant-1 --format '{{.Image}}'
    if ($LASTEXITCODE -or !$image) { throw 'Local Qdrant container not found' }
    docker volume inspect $volume | Out-Null
    if ($LASTEXITCODE) { throw 'Missing Qdrant volume' }
    $busy = docker ps -q --filter "volume=$volume"
    if ($LASTEXITCODE -or $busy) { throw 'Stop the local Qdrant first. The export needs an idle volume.' }
    docker run --rm -d --name $container -p 127.0.0.1:16333:6333 -v "${volume}:/source:ro" --entrypoint sh $image -c 'mkdir -p storage && cp -a /source/. storage/ && exec ./qdrant'
    if ($LASTEXITCODE) { throw 'Cannot create isolated local copy' }
    Push-Location $out
    try {
        $deadline = (Get-Date).AddMinutes(20)
        do {
            Start-Sleep -Seconds 5
            if ((Get-Date) -gt $deadline) { throw 'Copy startup timeout' }
            try {
                $info = Invoke-RestMethod 'http://127.0.0.1:16333/collections/public_docs' -TimeoutSec 5
            } catch { $info = $null }
        } until ($info.result.status -eq 'green')
        node (Join-Path $PSScriptRoot 'public_snapshot.mjs') $container
        if ($LASTEXITCODE) { throw 'Public export failed' }
    } finally {
        Pop-Location
        docker stop --time 60 $container
    }
}
if (!$PrepareOnly) {
    $options = @('publish','--host',$Server)
    if ($Password) { $options += '--password' }
    elseif (Test-Path -LiteralPath "$HOME/.ssh/legalsearch_corpus") { $options += '--blocks' }
    py -3.13 (Join-Path $PSScriptRoot 'corpus_server.py') @options
    if ($LASTEXITCODE) { throw 'Publication failed. Retry with -Resume.' }
}
