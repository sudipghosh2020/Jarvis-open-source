# Jarvis hands-free mode (wake word).
# Say "Jarvis <request>" and it answers out loud.
# After a reply you can keep talking for ~20 seconds without the wake word.
# Say "Jarvis, stop listening" or press Ctrl+C to stop.

$ErrorActionPreference = "Stop"
Set-Location "E:\Jarvis..python"
$env:Path = "$env:LOCALAPPDATA\Programs\Ollama;$env:USERPROFILE\.local\bin;$env:Path"
try { $Host.UI.RawUI.WindowTitle = "Jarvis Voice - listening" } catch { }

# Make sure Ollama is running (it usually auto-starts, but not always).
$ollamaUp = $false
try {
    $tcp = New-Object System.Net.Sockets.TcpClient
    $tcp.Connect("127.0.0.1", 11434)
    $ollamaUp = $tcp.Connected
    $tcp.Close()
} catch { $ollamaUp = $false }

if (-not $ollamaUp) {
    Write-Host "Starting Ollama..." -ForegroundColor DarkGray
    Start-Process -FilePath "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" `
        -ArgumentList "serve" -WindowStyle Hidden | Out-Null
    Start-Sleep -Seconds 5
}

Write-Host ""
Write-Host "  JARVIS - hands-free mode" -ForegroundColor Cyan
Write-Host "  Try: 'Jarvis, open notepad'" -ForegroundColor DarkGray
Write-Host "       'Jarvis, what is using the most memory?'" -ForegroundColor DarkGray
Write-Host "       'Jarvis, take a screenshot'" -ForegroundColor DarkGray
Write-Host "  After a reply, keep talking for 20 seconds without saying Jarvis." -ForegroundColor DarkGray
Write-Host "  Say 'Jarvis, stop listening' to exit." -ForegroundColor DarkGray
Write-Host ""

uv run python jarvis_voice.py --wake jarvis
Read-Host "`nSession ended. Press Enter to close"
