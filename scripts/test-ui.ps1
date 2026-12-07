param(
    [switch]$Headed
)

$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $PSScriptRoot
$testDirectory = Join-Path $projectRoot 'frontend-tests'
$toolsDirectory = Join-Path $projectRoot '.tools'

$architecture = $env:PROCESSOR_ARCHITEW6432
if (-not $architecture) {
    $architecture = $env:PROCESSOR_ARCHITECTURE
}

switch ($architecture) {
    { $_ -in 'AMD64', 'x64' } { $nodeArchitecture = 'x64'; break }
    'ARM64' { $nodeArchitecture = 'arm64'; break }
    default { throw "Nieobsługiwana architektura Windows: $architecture" }
}

if (-not (Test-Path $toolsDirectory)) {
    New-Item -ItemType Directory -Path $toolsDirectory | Out-Null
}

$cachedNode = Get-ChildItem -Path $toolsDirectory -Directory -Filter "node-v22.*-win-$nodeArchitecture" |
    Where-Object {
        (Test-Path (Join-Path $_.FullName 'node.exe')) -and
        (Test-Path (Join-Path $_.FullName 'npm.cmd'))
    } |
    Sort-Object LastWriteTime -Descending |
    Select-Object -First 1

if ($cachedNode) {
    $nodeDirectory = $cachedNode.FullName
} else {
    Write-Host 'Pobieranie przenosnego Node.js 22...'
    $versions = Invoke-RestMethod -Uri 'https://nodejs.org/dist/index.json'
    $version = $versions | Where-Object { $_.version -match '^v22\.' } | Select-Object -First 1
    if (-not $version) {
        throw 'Nie udalo sie znalezc wydania Node.js 22.'
    }

    $archiveName = "node-$($version.version)-win-$nodeArchitecture.zip"
    $archivePath = Join-Path $toolsDirectory $archiveName
    $downloadUrl = "https://nodejs.org/dist/$($version.version)"
    Invoke-WebRequest -UseBasicParsing -Uri "$downloadUrl/$archiveName" -OutFile $archivePath

    $checksums = (Invoke-WebRequest -UseBasicParsing -Uri "$downloadUrl/SHASUMS256.txt").Content
    $checksumLine = $checksums -split "`n" |
        Where-Object { $_ -match "\s+$([regex]::Escape($archiveName))\s*$" } |
        Select-Object -First 1
    if (-not $checksumLine) {
        throw "Brak sumy kontrolnej dla $archiveName."
    }

    $expectedHash = ($checksumLine -split '\s+')[0]
    $actualHash = (Get-FileHash -Path $archivePath -Algorithm SHA256).Hash
    if ($actualHash -ine $expectedHash) {
        throw "Nieprawidlowa suma kontrolna pobranego Node.js: $archiveName."
    }

    Expand-Archive -LiteralPath $archivePath -DestinationPath $toolsDirectory -Force
    Remove-Item -LiteralPath $archivePath
    $nodeDirectory = Join-Path $toolsDirectory "node-$($version.version)-win-$nodeArchitecture"
}

$env:Path = "$nodeDirectory;$env:Path"
$npm = Join-Path $nodeDirectory 'npm.cmd'

Push-Location $testDirectory
try {
    & $npm ci
    if ($LASTEXITCODE -ne 0) {
        throw "Instalacja zaleznosci testow nie powiodla sie (kod $LASTEXITCODE)."
    }

    if ($Headed) {
        & $npm test -- --headed
    } else {
        & $npm test
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Testy UI nie powiodly sie (kod $LASTEXITCODE)."
    }
} finally {
    Pop-Location
}
