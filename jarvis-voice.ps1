# Jarvis voice chat (push-to-talk).
# Double-click this file, or run it in PowerShell.
# Press Enter to record, speak, and wait for the reply. Ctrl+C to exit.

$ErrorActionPreference = "Stop"
Set-Location "E:\Jarvis..python"
$env:Path = "$env:LOCALAPPDATA\Programs\Ollama;$env:USERPROFILE\.local\bin;$env:Path"

Write-Host ""
Write-Host "  JARVIS - push-to-talk voice chat" -ForegroundColor Cyan
Write-Host "  Press Enter to speak, Ctrl+C to quit." -ForegroundColor DarkGray
Write-Host ""

uv run jarvis chat --voice
Read-Host "`nSession ended. Press Enter to close"
