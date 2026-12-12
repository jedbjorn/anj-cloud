# Verify the exact executables and DLLs shipped in the release.
param(
  [Parameter(Mandatory)][string]$BundlePath,
  [Parameter(Mandatory)][string]$SetupPath,
  [Parameter(Mandatory)][string]$RuntimeHashes,
  [switch]$Signed
)
$ErrorActionPreference = 'Stop'
$publisher = 'AnJ Arch-Tech LLC'
$programs = @('anj_cloud.exe', 'anj-cloud-manager.exe', 'anj_rootfs.dll')
$paths = @($programs | ForEach-Object { Join-Path $BundlePath $_ }) + $SetupPath
foreach ($path in $paths) {
  $name = Split-Path $path -Leaf
  $signature = Get-AuthenticodeSignature -LiteralPath $path
  if ($Signed) {
    if ($signature.Status -ne 'Valid' -or $signature.SignatureType -ne 'Authenticode' -or
        $signature.SignerCertificate.GetNameInfo('SimpleName', $false) -cne $publisher -or
        -not $signature.TimeStamperCertificate) {
      throw "$name must have a valid, timestamped Authenticode signature from $publisher (status: $($signature.Status))"
    }
    Write-Output "$name Valid, $publisher, timestamped"
  } else {
    if ($signature.Status -ne 'NotSigned' -or $signature.SignerCertificate) {
      throw "$name should be unsigned (status: $($signature.Status))"
    }
    Write-Output "$name NotSigned"
  }
}

$runtimes = Import-Csv -LiteralPath $RuntimeHashes
foreach ($runtime in $runtimes) {
  $path = Join-Path $BundlePath $runtime.name
  if ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $runtime.sha256) {
    throw "$($runtime.name) differs from its pre-signing staged bytes"
  }
}
Write-Output "Verified $(@($runtimes).Count) unchanged third-party DLLs."
