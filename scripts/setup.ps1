# One-time setup on a Windows PC. Start it by double-clicking Setup.cmd in the folder above.
# Safe to run again: it skips what is already there, keeps saved keys and repairs the rest.
# Works in the PowerShell that comes with Windows (5.1). Keep this file plain ASCII.
param(
    [string]$ShortcutFolder = [Environment]::GetFolderPath('Desktop'),
    [switch]$NoStart        # don't offer to open the editor at the end
)

$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$Root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $Root
$Todo = @()     # what is left for the person to do, shown at the end

function Step($text) { Write-Host "`n== $text" -ForegroundColor Cyan }
function Good($text) { Write-Host "   [ok] $text" -ForegroundColor Green }
function Note($text) { Write-Host "   $text" -ForegroundColor Yellow }
function Yes($question) { return (Read-Host "   $question [Y/n]").Trim() -notmatch '^(n|no)$' }
function Has($name) { return [bool](Get-Command $name -CommandType Application -ErrorAction SilentlyContinue) }

function Stop-Setup($text) {
    Write-Host "`n   Setup stopped: $text" -ForegroundColor Red
    Write-Host "   Fix that, then double-click Setup.cmd again. It carries on where it stopped."
    exit 1
}

# A program that was just installed is only on the PATH of new windows, so read it again.
function Update-Path {
    $all = @($env:Path) + [Environment]::GetEnvironmentVariable('Path', 'Machine') + [Environment]::GetEnvironmentVariable('Path', 'User')
    $all += Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links'
    $env:Path = (($all -join ';') -split ';' | Where-Object { $_ } | Select-Object -Unique) -join ';'
}

function Install-App($id, $label) {
    if (-not (Has 'winget')) {
        Stop-Setup "Windows' app installer (winget) is missing. Open the Microsoft Store, install or update 'App Installer'."
    }
    Write-Host "   Installing $label. Windows may ask for permission..."
    winget install --id $id -e --source winget --accept-package-agreements --accept-source-agreements | Out-Host
    Update-Path
}

# ---- FFmpeg ----------------------------------------------------------------------------------
# 7.0 or newer (older ones can't read the editor's render files), with the caption filter.
function Test-FFmpeg {
    if (-not (Has 'ffmpeg') -or -not (Has 'ffprobe')) { return 'missing' }
    $first = (ffmpeg -version | Select-Object -First 1)
    if ($first -match 'version n?(\d+)\.' -and [int]$Matches[1] -lt 7) { return 'old' }
    if (-not (ffmpeg -hide_banner -filters | Select-String -Pattern '\sass\s' -Quiet)) { return 'incomplete' }
    return 'ok'
}

# ---- keys ------------------------------------------------------------------------------------
$Keys = @(
    @{ Name = 'DEEPGRAM_API_KEY'; Label = 'Deepgram'; Need = 'NEEDED'; Why = 'turns speech into text'; Url = 'https://console.deepgram.com/' }
    @{ Name = 'GROQ_API_KEY'; Label = 'Groq'; Need = 'NEEDED'; Why = 'cleans captions, backup for speech to text'; Url = 'https://console.groq.com/keys' }
    @{ Name = 'GEMINI_API_KEY'; Label = 'Google Gemini'; Need = 'recommended'; Why = 'backup AI that also checks the edit'; Url = 'https://aistudio.google.com/apikey' }
    @{ Name = 'EXA_API_KEY'; Label = 'Exa'; Need = 'recommended'; Why = 'finds photos for the pop-up images'; Url = 'https://dashboard.exa.ai/api-keys' }
)
$EnvFile = Join-Path $Root '.env'

function Get-Key($name) {
    if (-not (Test-Path -LiteralPath $EnvFile)) { return '' }
    foreach ($line in [IO.File]::ReadAllLines($EnvFile)) {
        if ($line -match "^\s*$name\s*=\s*(.*?)\s*$") { return $Matches[1].Trim('"', "'") }
    }
    return ''
}

function Set-Key($name, $value) {
    $lines = [Collections.Generic.List[string]]([IO.File]::ReadAllLines($EnvFile))
    $at = $lines.FindIndex([Predicate[string]] { param($l) $l -match "^\s*$name\s*=" })
    if ($at -ge 0) { $lines[$at] = "$name=$value" } else { $lines.Add("$name=$value") }
    [IO.File]::WriteAllLines($EnvFile, $lines)      # UTF-8 without BOM: a BOM would break the first key
}

# Asks the service itself. $false only when it clearly says the key is wrong.
function Test-Key($name, $value) {
    switch ($name) {
        'DEEPGRAM_API_KEY' { $url = 'https://api.deepgram.com/v1/projects'; $head = @{ Authorization = "Token $value" } }
        'GROQ_API_KEY' { $url = 'https://api.groq.com/openai/v1/models'; $head = @{ Authorization = "Bearer $value" } }
        'GEMINI_API_KEY' { $url = 'https://generativelanguage.googleapis.com/v1beta/models'; $head = @{ 'x-goog-api-key' = $value } }
        default { return $true }        # Exa has no free way to check
    }
    try {
        Invoke-WebRequest -Uri $url -Headers $head -UseBasicParsing -TimeoutSec 20 | Out-Null
        return $true
    } catch {
        $code = 0
        if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode }
        return -not ($code -eq 401 -or ($name -eq 'GEMINI_API_KEY' -and $code -eq 400))
    }
}

function Get-Copied {
    try { return ([string](Get-Clipboard -Raw)).Trim() } catch { return '' }
}

function Read-Key($key) {
    Write-Host "`n   $($key.Label) ($($key.Need)): $($key.Why)" -ForegroundColor White
    Write-Host "   $($key.Url)"
    if ((Read-Host '   Press Enter to open that page, or type S to skip') -match '^\s*s') { return }
    try { Start-Process $key.Url } catch { Note 'Open the address above in your browser.' }
    Write-Host '   Sign in, create an API key and COPY it. You do not need to paste it here.'
    while ($true) {
        $typed = (Read-Host '   Press Enter once it is copied, or type S to skip').Trim()
        if ($typed -match '^s$') { return }
        $value = if ($typed) { $typed } else { Get-Copied }
        if ($value -notmatch '^[A-Za-z0-9_.\-]{20,200}$') { Note "What you copied doesn't look like a key. Copy it again."; continue }
        $same = $Keys | Where-Object { $_.Name -ne $key.Name -and (Get-Key $_.Name) -eq $value }
        if ($same) { Note 'That is still the key from before. Copy the new one.'; continue }
        if (-not (Test-Key $key.Name $value)) { Note "$($key.Label) says this key is wrong. Copy it again."; continue }
        Set-Key $key.Name $value
        Good "$($key.Label) key saved ($($value.Length) characters)"
        return
    }
}

# ==============================================================================================
Write-Host "`n  Shorts Editor setup" -ForegroundColor Cyan
Write-Host "  This installs FFmpeg (video), uv and Python packages, saves your free API keys on this PC"
Write-Host "  and puts a shortcut on the desktop. Installing accepts the licences of those programs."
if (-not (Yes 'Go ahead?')) { exit 0 }

$free = [math]::Round((Get-PSDrive ($Root.Substring(0, 1))).Free / 1GB)
if ($free -lt 15) { Note "Only $free GB free on this drive. Videos need room: 15 GB or more is better." }
if ($env:OneDrive -and $Root.StartsWith($env:OneDrive, [StringComparison]::OrdinalIgnoreCase)) {
    Note 'This folder is inside OneDrive, which would upload every video you edit.'
    Note 'Better: close this, move the folder to C:\ShortsEditor and run Setup.cmd there.'
    if (-not (Yes 'Continue here anyway?')) { exit 0 }
}

Step '1/6  FFmpeg'
Update-Path
$state = Test-FFmpeg
if ($state -ne 'ok') {
    if ($state -ne 'missing') { Note "The FFmpeg on this PC is $state, installing a current one." }
    Install-App 'Gyan.FFmpeg' 'FFmpeg'
    $state = Test-FFmpeg
}
if ($state -eq 'old' -or $state -eq 'incomplete') {
    Stop-Setup "Windows still finds the $state FFmpeg first: $((Get-Command ffmpeg -CommandType Application | Select-Object -First 1).Source). Uninstall or remove that one."
}
if ($state -ne 'ok') { Stop-Setup 'FFmpeg could not be installed.' }
Good 'FFmpeg'

Step '2/6  Python and packages (a few minutes the first time)'
if (-not (Has 'uv')) { Install-App 'astral-sh.uv' 'uv' }
if (-not (Has 'uv')) { Stop-Setup 'uv could not be installed.' }
uv sync --frozen --python 3.11
if ($LASTEXITCODE -ne 0) { Stop-Setup 'The Python packages could not be installed (see above). Is the internet working?' }
$Python = Join-Path $Root '.venv\Scripts\python.exe'
& $Python -c 'import cv2, numpy, resvg_py, PIL, editor.web.app'
if ($LASTEXITCODE -ne 0) {
    Note 'A Microsoft runtime seems to be missing, installing it.'
    Install-App 'Microsoft.VCRedist.2015+.x64' 'the Microsoft Visual C++ runtime'
    & $Python -c 'import cv2, numpy, resvg_py, PIL, editor.web.app'
    if ($LASTEXITCODE -ne 0) { Stop-Setup 'The packages are installed but do not start (see above).' }
}
Good 'Python and packages'

Step '3/6  API keys'
if (-not (Test-Path -LiteralPath $EnvFile)) { Copy-Item -LiteralPath (Join-Path $Root '.env.example') -Destination $EnvFile }
Write-Host '   All free to start. They are saved only on this PC, in the file .env. Never share that file.'
foreach ($key in $Keys) {
    if (Get-Key $key.Name) { Good "$($key.Label) key is already saved" } else { Read-Key $key }
}
if (-not (Get-Key 'DEEPGRAM_API_KEY') -and -not (Get-Key 'GROQ_API_KEY')) {
    $Todo += 'Add a Deepgram or Groq key: without one no video can be edited. Run Setup.cmd again.'
}

Step '4/6  Antigravity (recommended)'
Write-Host "   Google's AI does the smart part: what to cut, images, zooms, checking. It runs on your own Google account."
Update-Path
$agy = Join-Path $env:LOCALAPPDATA 'agy\bin\agy.exe'
function Get-Agy { if (Has 'agy') { return 'agy' } elseif (Test-Path -LiteralPath $agy) { return $agy } }
$had = [bool](Get-Agy)
if ($had) { Good 'Antigravity is already installed' }
elseif (Yes 'Install it?') { Install-App 'Google.AntigravityCLI' 'the Antigravity CLI' }
if (Get-Agy) {
    $question = if ($had) { 'Sign in now? (say N if you already did)' } else { 'Sign in now?' }
    if (Yes $question) {
        Write-Host '   A new window opens. Sign in with Google there; when it is ready for a message, close that window.'
        # Not -Wait: that would also wait for the helper it leaves running in the background.
        try { (Start-Process -FilePath (Get-Agy) -WorkingDirectory $env:USERPROFILE -PassThru).WaitForExit() }
        catch { $Todo += "Sign in to Antigravity: open a terminal and type agy." }
    } elseif (-not $had) { $Todo += 'Sign in to Antigravity: open a terminal and type agy.' }
} else { $Todo += 'Optional: run Setup.cmd again to add Antigravity. Edits work without it, just less clever.' }

Step '5/6  Desktop shortcut'
try {
    $link = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $ShortcutFolder 'Shorts Editor.lnk'))
    $link.TargetPath = Join-Path $Root 'Start Shorts Editor.cmd'
    $link.WorkingDirectory = $Root
    $link.IconLocation = (Join-Path $Root 'editor\web\static\editor.ico') + ',0'
    $link.Description = 'Opens the Shorts Editor in your browser'
    $link.Save()
    Good "'Shorts Editor' is on the desktop"
} catch {
    $Todo += "No shortcut could be made. Open 'Start Shorts Editor.cmd' in $Root instead."
}

Step '6/6  Check'
& $Python -m editor check
if ($LASTEXITCODE -ne 0) { Note 'NVENC is only for NVIDIA graphics cards. Without it everything works, rendering is slower.' }

Write-Host "`n  Done." -ForegroundColor Green
foreach ($t in $Todo) { Note "Still to do: $t" }
Write-Host "  To edit: double-click 'Shorts Editor' on the desktop. Keep its black window open while you work."
if (-not $NoStart -and (Yes 'Open the editor now?')) {
    Start-Process -FilePath (Join-Path $Root 'Start Shorts Editor.cmd') -WorkingDirectory $Root
}
exit 0
