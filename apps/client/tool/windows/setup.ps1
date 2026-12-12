# Build the unsigned setup from an existing package.ps1 zip; signing happens afterward.
param(
  [Parameter(Mandatory)][string]$ZipPath,
  [Parameter(Mandatory)][string]$OutputDirectory,
  [Parameter(Mandatory)][string]$Version,
  [string]$Compiler = 'C:\anj\toolchains\inno-6.4.0\ISCC.exe'
)

$ErrorActionPreference = 'Stop'
$zip = (Get-Item -LiteralPath $ZipPath).FullName
if ((Split-Path $zip -Leaf) -cnotmatch '^anj-cloud-([0-9a-f]{12})-windows-x86_64\.zip$') {
  throw 'Expected an anj-cloud-<commit12>-windows-x86_64.zip from package.ps1'
}
$top = "anj-cloud-windows-x86_64-$($Matches[1])"
if ($Version -cnotmatch '^[0-9]{4}\.[0-9]{1,2}\.[0-9]{1,2}\.[0-9]{1,10}$') {
  throw 'Expected the release version (YYYY.MM.DD.N)'
}

Add-Type -AssemblyName System.IO.Compression.FileSystem
$archive = [IO.Compression.ZipFile]::OpenRead($zip)
try {
  $entry = $archive.GetEntry("$top/bundle-receipt.json")
  if (-not $entry) { throw 'The Windows package has no bundle receipt' }
  $reader = [IO.StreamReader]::new($entry.Open())
  try { $receipt = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
  if ($receipt.version -cne $Version -or $receipt.version_code -ne [long]($Version.Split('.')[-1])) {
    throw 'The requested version does not match the Windows package receipt'
  }
} finally {
  $archive.Dispose()
}

# Win32 version resources hold four 16-bit integers. The text version always has the full release number.
$fields = $Version.Split('.')
$fields[3] = [string]([long]$fields[3] % 65536)
$fileVersion = $fields -join '.'
$sha = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash.ToLowerInvariant()
$out = (New-Item -ItemType Directory -Force $OutputDirectory).FullName
& $Compiler "/O$out" "/DReleaseZip=$zip" "/DReleaseTop=$top" "/DReleaseSha=$sha" `
  "/DReleaseVersion=$Version" "/DFileVersion=$fileVersion" (Join-Path $PSScriptRoot 'setup.iss')
if ($LASTEXITCODE -ne 0) { throw "Inno Setup compilation failed ($LASTEXITCODE)" }
