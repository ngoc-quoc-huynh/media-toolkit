# Run from the repository root on a disposable Windows runner. The test installs the app.
$ErrorActionPreference = 'Stop'
$python = Join-Path (mise where python) 'python.exe'
$env:PYTHONPATH = 'src'

$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
$vs = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (-not $vs) { throw 'Visual Studio x64 build tools not found' }
& "$vs\Common7\Tools\Launch-VsDevShell.ps1" -Arch amd64 -HostArch amd64 -SkipAutomaticLocation

& $python scripts/build_windows.py
if ($LASTEXITCODE) { exit $LASTEXITCODE }
& $python tests/installer.py
exit $LASTEXITCODE
