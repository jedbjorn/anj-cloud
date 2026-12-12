# Install the pinned compiler privately, for the Windows seat and release runner.
param([string]$Directory = 'C:\anj\toolchains\inno-6.4.0')

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$installerUrl = 'https://github.com/jrsoftware/issrc/releases/download/is-6_4_0/innosetup-6.4.0.exe'
$installerSha = 'a360db165cfb1d42d195b020700181e7eaf5db45c1249a24edb51c3c33e9d659'
$directoryPath = [IO.Path]::GetFullPath($Directory)
$compiler = Join-Path $directoryPath 'ISCC.exe'

if (-not (Test-Path -LiteralPath $compiler -PathType Leaf)) {
  $download = Join-Path ([IO.Path]::GetTempPath()) "innosetup-$([Guid]::NewGuid().ToString('N')).exe"
  try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest $installerUrl -OutFile $download -UseBasicParsing
    if ((Get-FileHash -LiteralPath $download -Algorithm SHA256).Hash -ine $installerSha) {
      throw 'Inno Setup installer SHA-256 mismatch'
    }
    $options = '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CURRENTUSER /PORTABLE=1 /DIR="' + $directoryPath + '"'
    $process = Start-Process $download -ArgumentList $options -Wait -PassThru
    if ($process.ExitCode -ne 0) { throw "Inno Setup installer exited with $($process.ExitCode)" }
  } finally {
    Remove-Item -LiteralPath $download -Force -ErrorAction SilentlyContinue
  }
}

if (-not (Test-Path -LiteralPath $compiler -PathType Leaf)) {
  throw 'Inno Setup did not install ISCC.exe'
}
$compiler
