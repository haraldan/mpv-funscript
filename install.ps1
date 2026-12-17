# Install the mpv bridge and its mpv script, and the HereSphere bridge, for the
# current user on Windows. Installs uv first if it's missing.
#
#   .\install.ps1                  mpv's into its config folder (see below)
#   .\install.ps1 -MpvDir <folder> mpv's into that config folder instead
#   .\install.ps1 -SteamVR         also have SteamVR start the HereSphere bridge
#   .\install.ps1 -StashApiKey <k> set the Stash API key the HereSphere bridge
#                                  fetches scripts with (asked for if unset)
#
# The HereSphere bridge goes to %LOCALAPPDATA%\mpv-funscript\heresphere. Once
# registered with SteamVR, every install registers the new copy again, which
# needs SteamVR running.
param([string]$MpvDir, [switch]$SteamVR, [string]$StashApiKey)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Find-Uv { Get-Command uv -ErrorAction SilentlyContinue }

if (-not (Find-Uv)) {
    Write-Host "Installing uv"
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        winget install --id astral-sh.uv --exact --silent --accept-source-agreements --accept-package-agreements
        if ($LASTEXITCODE) { throw "winget couldn't install uv" }
    } else {
        Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
    }
    # Pick up the PATH entry the installer added, without a new terminal
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
        [Environment]::GetEnvironmentVariable("Path", "User")
    if (-not (Find-Uv)) { throw "uv is installed but not on PATH yet; open a new terminal and rerun" }
}

# The folder mpv reads its config from: MPV_HOME if set, else portable_config
# beside mpv.exe if that exists, else %APPDATA%\mpv
if (-not $MpvDir) {
    $mpvHome = $env:MPV_HOME
    if (-not $mpvHome) { $mpvHome = [Environment]::GetEnvironmentVariable("MPV_HOME", "User") }
    $mpv = Get-Command mpv -ErrorAction SilentlyContinue
    $portable = if ($mpv) { Join-Path (Split-Path $mpv.Source) "portable_config" }
    $MpvDir = if ($mpvHome) { $mpvHome }
        elseif ($portable -and (Test-Path $portable)) { $portable }
        else { Join-Path $env:APPDATA "mpv" }
}

$dir = Join-Path $MpvDir "scripts\funscript"
New-Item -ItemType Directory -Force $dir | Out-Null
Copy-Item funscript.lua (Join-Path $dir "main.lua")
Copy-Item mpv-funscript.py, bridge_core.py $dir
# Where earlier versions installed; it would also load as "funscript"
Remove-Item (Join-Path $MpvDir "scripts\funscript.lua") -ErrorAction Ignore

$heresphere = Join-Path $env:LOCALAPPDATA "mpv-funscript\heresphere"
New-Item -ItemType Directory -Force $heresphere | Out-Null
Copy-Item heresphere-funscript.py, vr_overlay.py, bridge_core.py $heresphere
$heresphereBridge = Join-Path $heresphere "heresphere-funscript.py"

# Stash's API key goes in the HereSphere bridge's config, keeping what else is
# there. Asked for only while none is set, so reinstalls don't ask again.
$config = Join-Path $env:LOCALAPPDATA "mpv-funscript\heresphere.json"
$settings = if (Test-Path $config) { Get-Content -Raw $config | ConvertFrom-Json } else { [pscustomobject]@{} }
if (-not $StashApiKey -and -not $settings.stash_api_key) {
    $secret = Read-Host -AsSecureString "Stash API key for HereSphere scripts (Stash: Settings > Security; Enter to skip)"
    $StashApiKey = [Net.NetworkCredential]::new("", $secret).Password
}
if ($StashApiKey) {
    $settings | Add-Member -Force stash_api_key $StashApiKey
    [IO.File]::WriteAllText($config, ($settings | ConvertTo-Json -Depth 10) + "`n")
    Write-Host "Saved the Stash API key in $config"
}

# Fetch the dependencies now, rather than on the first scripted video
uv sync --quiet --script (Join-Path $dir "mpv-funscript.py")
if ($LASTEXITCODE) { throw "uv couldn't fetch the mpv bridge's dependencies" }
uv sync --quiet --script $heresphereBridge
if ($LASTEXITCODE) { throw "uv couldn't fetch the HereSphere bridge's dependencies" }

$manifest = Join-Path $env:LOCALAPPDATA "mpv-funscript\heresphere-funscript.vrmanifest"
if ($SteamVR -or (Test-Path $manifest)) {
    if (Get-Process vrserver -ErrorAction SilentlyContinue) {
        uv run --quiet --script $heresphereBridge --register
        if ($LASTEXITCODE) { throw "couldn't register the HereSphere bridge with SteamVR" }
    } else {
        Write-Warning "SteamVR isn't running, so it still starts the previous HereSphere bridge (if any). Start it and rerun to register this one."
    }
}

if (-not (Get-Command uvw -ErrorAction SilentlyContinue)) {
    Write-Warning "uvw isn't on PATH; mpv starts the bridge with it. Update uv (uv self update or winget upgrade astral-sh.uv)."
}
Write-Host "Installed $dir and $heresphere"
