# Synthesizes the benchmark utterance corpus with Windows SAPI (System.Speech), at
# 16kHz mono 16-bit PCM — the exact format the phone records in (docs/PROTOCOL.md
# "Voice audio (binary)"), so Whisper sees the same input shape it sees in production.
# Regenerate with:  powershell -ExecutionPolicy Bypass -File scripts/make_bench_audio.ps1
param([string]$OutDir = "tests/fixtures/audio/bench")

Add-Type -AssemblyName System.Speech
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, `
    [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, `
    [System.Speech.AudioFormat.AudioChannel]::Mono)

$utterances = Get-Content "scripts/bench_utterances.txt" | Where-Object { $_ -and -not $_.StartsWith('#') }

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

# Two voices where available: a single TTS voice would let a model overfit one timbre.
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
$voices = @($synth.GetInstalledVoices() | Where-Object { $_.Enabled } | ForEach-Object { $_.VoiceInfo.Name })
Write-Host "voices: $($voices -join ', ')"

$i = 0
foreach ($line in $utterances) {
    $parts = $line -split '\|', 2
    $slug = $parts[0].Trim()
    $text = $parts[1].Trim()
    $voice = $voices[$i % $voices.Count]
    $synth.SelectVoice($voice)
    $path = Join-Path (Resolve-Path $OutDir) ("{0}.wav" -f $slug)
    $synth.SetOutputToWaveFile($path, $fmt)
    $synth.Speak($text)
    $synth.SetOutputToNull()
    Write-Host ("{0,-34} [{1}] {2}" -f $slug, $voice, $text)
    $i++
}
$synth.Dispose()
Write-Host "wrote $i files to $OutDir"
