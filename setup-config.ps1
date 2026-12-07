# SPDX-License-Identifier: GPL-3.0-or-later
param(
    [string]$PythonPath = "",
    [string]$ConfigPath = (Join-Path $PSScriptRoot "config.json")
)

$ErrorActionPreference = "Stop"

function Resolve-PythonExecutable {
    param([string]$PreferredPath)

    $candidates = @()
    if (-not [string]::IsNullOrWhiteSpace($PreferredPath)) {
        $candidates += $PreferredPath
    }

    $pyCmd = Get-Command py.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pyCmd) {
        try {
            $resolved = (& $pyCmd.Source -3 -c "import sys; print(sys.executable) if sys.version_info >= (3, 9) else sys.exit(1)" 2>$null | Select-Object -First 1)
            if ($resolved) { $candidates += $resolved.Trim() }
        }
        catch {}
    }

    $pythonCmd = Get-Command python.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pythonCmd) {
        $candidates += $pythonCmd.Source
    }

    if ($env:LOCALAPPDATA) {
        Get-ChildItem -Path (Join-Path $env:LOCALAPPDATA "Programs\Python\Python3*\python.exe") -File -ErrorAction SilentlyContinue |
            Sort-Object FullName -Descending |
            ForEach-Object { $candidates += $_.FullName }
    }

    foreach ($cand in $candidates) {
        if ([string]::IsNullOrWhiteSpace($cand) -or -not (Test-Path -LiteralPath $cand -PathType Leaf)) {
            continue
        }
        try {
            & $cand -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" *> $null
            if ($LASTEXITCODE -eq 0) {
                return (Resolve-Path -LiteralPath $cand).Path
            }
        }
        catch {}
    }

    throw "Python 3.9 or newer was not found. Install Python 3.9+ and run start.bat again."
}

$vscodeMcp = Join-Path $PSScriptRoot "vscode_mcp.py"
if (-not (Test-Path -LiteralPath $vscodeMcp -PathType Leaf)) {
    throw "VS Code MCP script was not found at '$vscodeMcp'."
}

$resolvedPython = Resolve-PythonExecutable -PreferredPath $PythonPath

$existingEnv = [pscustomobject]@{}
if (Test-Path -LiteralPath $ConfigPath) {
    try {
        $existingConfig = Get-Content -LiteralPath $ConfigPath -Raw | ConvertFrom-Json
        if ($existingConfig -and $existingConfig.mcpServers -and $existingConfig.mcpServers.vscode -and
            ($existingConfig.mcpServers.vscode.env -is [System.Management.Automation.PSCustomObject])) {
            $existingEnv = $existingConfig.mcpServers.vscode.env
            if ($existingEnv.PSObject.Properties["VSCODE_WORKSPACE_PATH"]) {
                $existingEnv.PSObject.Properties.Remove("VSCODE_WORKSPACE_PATH")
            }
        }
    }
    catch {
        throw "Could not read '$ConfigPath' as JSON. Fix or remove this local configuration, then run start.bat again. $($_.Exception.Message)"
    }
}

$configuration = [pscustomobject]@{
    mcpServers = [pscustomobject]@{
        vscode = [pscustomobject]@{
            command = $resolvedPython
            args = @($vscodeMcp)
            env = $existingEnv
        }
    }
}

$json = ConvertTo-Json -InputObject $configuration -Depth 20
$utf8WithoutBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($ConfigPath, "$json`n", $utf8WithoutBom)

Write-Host "VS Code MCP configured: $resolvedPython $vscodeMcp"
Write-Host "Open a project folder in VS Code before starting the agent in Gemini."
