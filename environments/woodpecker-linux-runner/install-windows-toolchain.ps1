$ErrorActionPreference = 'Stop'
$root = 'C:\ArteamisCI'
$tools = "$root\tools"
New-Item -ItemType Directory -Force $tools | Out-Null
Start-Transcript -Path "$root\toolchain.log" -Append
function Fetch($Uri, $File, $Digest) {
  if (-not (Test-Path -LiteralPath $File)) {
    Write-Output "Downloading $(Split-Path $File -Leaf)"
    Invoke-WebRequest -UseBasicParsing -Uri $Uri -OutFile $File
  }
  if ($Digest -and (Get-FileHash -LiteralPath $File -Algorithm SHA256).Hash -ne $Digest) {
    throw "Checksum mismatch for $File"
  }
}
function RunInstaller($File, [string[]]$Arguments) {
  $result = Start-Process -FilePath $File -ArgumentList $Arguments -Wait -PassThru
  if ($result.ExitCode -notin @(0, 3010)) { throw "Installer $(Split-Path $File -Leaf) exit $($result.ExitCode)" }
}
function Unzip($Archive, $Destination) {
  New-Item -ItemType Directory -Force $Destination | Out-Null
  tar.exe -xf $Archive -C $Destination
  if ($LASTEXITCODE -ne 0) { throw "Extract failed for $Archive" }
}
try {
  if (-not (Test-Path "$tools\vs\VC\Auxiliary\Build\vcvarsall.bat")) {
    Fetch 'https://aka.ms/vs/17/release/vs_BuildTools.exe' "$tools\vs_BuildTools.exe" $null
    $signature = Get-AuthenticodeSignature "$tools\vs_BuildTools.exe"
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'Microsoft') {
      throw 'Visual Studio installer signature verification failed'
    }
    RunInstaller "$tools\vs_BuildTools.exe" @('--quiet','--wait','--norestart',
      '--installPath', "$tools\vs", '--add','Microsoft.VisualStudio.Workload.VCTools',
      '--add','Microsoft.VisualStudio.Component.VC.Tools.x86.x64',
      '--add','Microsoft.VisualStudio.Component.VC.Tools.ARM64',
      '--add','Microsoft.VisualStudio.Component.VC.Llvm.Clang',
      '--add','Microsoft.VisualStudio.Component.Windows11SDK.26100')
  }
  Fetch 'https://nodejs.org/dist/v24.10.0/node-v24.10.0-win-x64.zip' "$tools\node.zip" 'adc1a2d5ca79c92e94f3a58c3ec0efa76bdb488769ba4d4b50990e4c84896060'
  Unzip "$tools\node.zip" "$tools"
  Fetch 'https://github.com/StrawberryPerl/Perl-Dist-Strawberry/releases/download/SP_54051_64bit/strawberry-perl-5.40.5.1-64bit-portable.zip' "$tools\perl.zip" '6619fe7eeef921ccddb4aac3972fb602a0c690a3074205b863ade998d7bc79a6'
  Unzip "$tools\perl.zip" "$tools\perl"
  Fetch 'https://github.com/mozilla/sccache/releases/download/v0.20.1/sccache-v0.20.1-x86_64-pc-windows-msvc.zip' "$tools\sccache.zip" 'ca500a01139e9af8d5f5a5e69b6a0dd941ed79ed3399a91cc35bba484fe732fa'
  Unzip "$tools\sccache.zip" "$tools\sccache"
  Fetch 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip' "$tools\python.zip" $null
  Unzip "$tools\python.zip" "$tools\python"
  Fetch 'https://www.nasm.us/pub/nasm/releasebuilds/2.16.03/win64/nasm-2.16.03-win64.zip' "$tools\nasm.zip" $null
  Unzip "$tools\nasm.zip" "$tools"
  Fetch 'https://awscli.amazonaws.com/AWSCLIV2.msi' "$tools\AWSCLIV2.msi" $null
  if ((Get-AuthenticodeSignature "$tools\AWSCLIV2.msi").Status -ne 'Valid') { throw 'AWS CLI MSI signature invalid' }
  RunInstaller 'msiexec.exe' @('/i',"$tools\AWSCLIV2.msi",'/qn','/norestart')
  Fetch 'https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.2/Git-2.56.1.2-64-bit.exe' "$tools\Git-2.56.1.2-64-bit.exe" '4666c08263a3d9e2b2631cc27a4b4b4fac67ce9815470b8fe10219dc09bd8b1f'
  RunInstaller "$tools\Git-2.56.1.2-64-bit.exe" @('/VERYSILENT','/NORESTART',"/DIR=$tools\git")
  $env:CARGO_HOME="$root\cargo"
  $env:RUSTUP_HOME="$root\rustup"
  Fetch 'https://static.rust-lang.org/rustup/dist/x86_64-pc-windows-msvc/rustup-init.exe' "$tools\rustup-init.exe" $null
  RunInstaller "$tools\rustup-init.exe" @('-y','--no-modify-path','--default-toolchain','1.100.1')
  & "$env:CARGO_HOME\bin\rustup.exe" target add x86_64-pc-windows-msvc aarch64-pc-windows-msvc
  if ($LASTEXITCODE) { throw 'Rust target installation failed' }
  $node="$tools\node-v24.10.0-win-x64"
  $env:Path="$node;$env:Path"
  & "$node\npm.cmd" install --prefix "$tools\pnpm" pnpm@11.17.0 --no-audit --no-fund
  if ($LASTEXITCODE) { throw 'pnpm installation failed' }
  'ready' | Set-Content "$root\toolchain.status"
} catch {
  $_.Exception.Message | Set-Content "$root\toolchain.status"
  throw
} finally {
  Stop-Transcript
}
